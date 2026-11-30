"""Archive format v2: packs grouped by product, account and message month, with envelope encryption.

Each pack is a gzip tar of one account's attachments from one month, encrypted with its own
random key. The manifest beside it is a JSON document encrypted with the master key (the
installation's recovery.key); it carries the pack key, so changing the master key only means
re-encrypting manifests. Both files open with GnuPG alone:

    gpg -d x.manifest                        # master passphrase -> JSON with pack_key
    gpg -d x.pack | tar xz                   # pack_key as passphrase

Layout under the cloud root:

    FORMAT                                    plaintext version marker
    data/<product>/<account dir>/<month>/<product>_<month>_<device>_p<seq>.pack|.manifest

See docs/design/format-v2.md for the reasoning behind each choice.
"""
import collections
import contextlib
from decimal import Decimal
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import tarfile
import time

FORMAT_VERSION = 2
MIB = 1024 ** 2
BATCH = 64 * MIB
LIMIT = 1000
UNDATED = "undated"
SAFE = re.compile(r"[^A-Za-z0-9._-]")
MONTH = re.compile(r"(19|20)\d\d-(0[1-9]|1[0-2])")

# Folder names inside each app that mark the attachment kind.
QQ_KINDS = {"Pic": "image", "Video": "video", "File": "file", "Emoji": "sticker", "Ptt": "voice"}
WECHAT_KINDS = {"video": "video", "file": "file"}
WECHAT_ATTACH_KINDS = {"Img": "image", "Video": "video", "File": "file"}


class Entry(collections.namedtuple("Entry", "product account logical month kind conversation")):
    """Where one attachment belongs in the v2 layout.

    logical is the path inside the account folder, the same on macOS and Windows, so an
    archive made on one restores on the other.
    """

    @property
    def group(self):
        return self.product, self.account, self.month


def classify(rel):
    """Place an archive path (relative to the app data root, as in the v1 index) in the layout."""
    parts = rel.split("/")
    if "xwechat_files" in parts:
        at = parts.index("xwechat_files")
        product, account, rest = "wechat", parts[at + 1], parts[at + 2:]
        if rest[:1] != ["msg"] or len(rest) < 3:
            raise ValueError(f"无法识别的微信附件路径：{rel}")
        if rest[1] == "attach" and len(rest) >= 4:
            conversation = rest[2]
            kind = next((WECHAT_ATTACH_KINDS[p] for p in rest[3:-1] if p in WECHAT_ATTACH_KINDS), "other")
        else:
            conversation, kind = None, WECHAT_KINDS.get(rest[1], "other")
    elif "nt_data" in parts:
        at = parts.index("nt_data")
        # macOS: .../QQ/<account>/nt_data; Windows: Tencent Files/<account>/nt_qq/nt_data.
        owner = at - 2 if parts[at - 1] == "nt_qq" else at - 1
        product, account, rest = "qq", parts[owner], parts[at:]
        if owner < 1 or len(rest) < 3:
            raise ValueError(f"无法识别的 QQ 附件路径：{rel}")
        conversation, kind = None, QQ_KINDS.get(rest[1], "other")
    else:
        raise ValueError(f"无法识别的附件路径：{rel}")
    month = next((p for p in rest[1:-1] if MONTH.fullmatch(p)), UNDATED)
    return Entry(product, account, "/".join(rest), month, kind, conversation)


# Where each app keeps an account's attachments, per platform, relative to the app data root.
APP_FOLDERS = {
    ("mac", "qq"): "com.tencent.qq/Data/Library/Application Support/QQ/{account}",
    ("mac", "wechat"): "com.tencent.xinWeChat/Data/Documents/xwechat_files/{account}",
    ("win", "qq"): "Tencent Files/{account}/nt_qq",
    ("win", "wechat"): "xwechat_files/{account}",
}


def local_rel(platform, product, account, logical):
    """The archive path (as classify reads it) of a logical path on the given platform."""
    parts = [account, *logical.split("/")]
    if any(part in ("", ".", "..") or "\0" in part or "/" in part for part in parts):
        raise ValueError("清单包含不安全的路径")
    return APP_FOLDERS[(platform, product)].format(account=account) + "/" + logical


def account_dir(account):
    """Cloud folder name for an account: safe characters only, long IDs partly hidden.

    The folder name can never change once packs are uploaded, and the cloud listing is
    readable without the master key, so it shows only enough to tell accounts apart.
    """
    if SAFE.search(account) or not account:
        # Names outside the safe set would collide once characters are replaced; a hash keeps them apart.
        return "acct-" + hashlib.sha256(account.encode()).hexdigest()[:8]
    return account if len(account) <= 8 else f"{account[:4]}-{account[-4:]}"


def new_device_id(platform):
    """Short random device label written into every pack name this device uploads."""
    return platform + secrets.token_hex(2)


def pack_stem(product, month, device, seq):
    return f"{product}_{month}_{device}_p{seq:03d}"


def remote_folder(product, account, month):
    return f"data/{product}/{account_dir(account)}/{month}"


def next_sequence(existing, product, month, device):
    """First sequence number after this device's packs already in the folder."""
    prefix = f"{product}_{month}_{device}_p"
    used = [int(stem[len(prefix):]) for stem in existing
            if stem.startswith(prefix) and stem[len(prefix):].isdigit()]
    return max(used, default=0) + 1


def format_marker():
    """Contents of the FORMAT file at the cloud root. Plaintext, so it must stay free of secrets."""
    return (json.dumps({"format": FORMAT_VERSION, "app": "chat-media-vault"}) + "\n").encode()


class Batcher:
    """Collect attachments into per-(product, account, month) batches of at most BATCH bytes or LIMIT files.

    add() returns the batches it closed; drain() returns what is left once the scan ends.
    An attachment larger than BATCH gets a batch of its own.
    """

    def __init__(self, batch=BATCH, limit=LIMIT):
        self.batch, self.limit = batch, limit
        self.open = {}

    def add(self, rel, sig):
        entry = classify(rel)
        rows, size = self.open.get(entry.group, ([], 0))
        closed = []
        if rows and (size + sig[2] > self.batch or len(rows) >= self.limit):
            closed.append((entry.group, rows))
            rows, size = [], 0
        rows.append((rel, sig, entry))
        self.open[entry.group] = (rows, size + sig[2])
        return closed

    def drain(self):
        closed = [(group, rows) for group, (rows, _) in sorted(self.open.items()) if rows]
        self.open = {}
        return closed


class GPG:
    """GnuPG invocations for the master key (a passphrase file) and per-pack keys (passed by pipe)."""

    def __init__(self, binary, homedir, master_key_file):
        self.base = [str(binary), "--no-options", "--homedir", str(homedir), "--batch",
                     "--no-symkey-cache", "--pinentry-mode", "loopback"]
        self.master = str(master_key_file)

    def _with_master(self, args):
        return self.base + ["--passphrase-file", self.master] + args

    @contextlib.contextmanager
    def _with_key(self, key, args, **popen):
        # The pack key goes through a pipe so it never touches the disk unencrypted.
        read, write = os.pipe()
        try:
            os.write(write, key.encode() + b"\n")
            os.close(write)
            write = None
            with subprocess.Popen(self.base + ["--passphrase-fd", str(read)] + args,
                                  pass_fds=(read,), **popen) as proc:
                os.close(read)
                read = None
                yield proc
        finally:
            for fd in (read, write):
                if fd is not None:
                    os.close(fd)

    def encrypt_with_key(self, key, output, **popen):
        return self._with_key(key, ["--cipher-algo", "AES256", "--compress-algo", "none",
                                    "--output", str(output), "--symmetric"], stdin=subprocess.PIPE, **popen)

    def decrypt_with_key(self, key, package):
        return self._with_key(key, ["--decrypt", str(package)], stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL)

    def seal_manifest(self, manifest, output):
        data = json.dumps(manifest, ensure_ascii=False, sort_keys=True).encode()
        subprocess.run(self._with_master(["--cipher-algo", "AES256", "--output", str(output), "--symmetric"]),
                       input=data, check=True, capture_output=True)

    def open_manifest(self, path):
        result = subprocess.run(self._with_master(["--decrypt", str(path)]), capture_output=True)
        if result.returncode:
            raise RuntimeError(f"无法用主密钥解开清单 {Path(path).name}")
        manifest = json.loads(result.stdout)
        if manifest.get("format") != FORMAT_VERSION:
            raise RuntimeError(f"清单 {Path(path).name} 的格式版本 {manifest.get('format')} 不受支持")
        return manifest


class HashReader:
    def __init__(self, stream):
        self.stream = stream
        self.digest = hashlib.sha256()

    def read(self, size):
        chunk = self.stream.read(size)
        self.digest.update(chunk)
        return chunk


def file_hash(path):
    digest = hashlib.sha256()
    with open(path, "rb") as src:
        for chunk in iter(lambda: src.read(MIB), b""):
            digest.update(chunk)
    return digest.hexdigest()


def seal(group, rows, locate, signature, gpg, out_dir, device, seq, platform):
    """Pack and encrypt one batch into out_dir. Return (manifest dict or None, files locked by another program).

    out_dir should be a fresh temporary folder: a pack that fails part way is left there unfinished.

    rows are (rel, sig, entry) from Batcher. A file that vanished or changed since the scan
    is left for the next run; one that changes while being read stops the pack.
    """
    product, account, month = group
    stem = pack_stem(product, month, device, seq)
    package = Path(out_dir) / (stem + ".pack")
    key = secrets.token_urlsafe(32)
    files, locked = [], 0
    with gpg.encrypt_with_key(key, package) as proc:
        with proc.stdin, gzip.GzipFile(fileobj=proc.stdin, mode="wb", compresslevel=1) as gz, \
                tarfile.open(fileobj=gz, mode="w|") as tar:
            for rel, sig, entry in rows:
                path = locate(rel)
                if path.resolve() != path:
                    continue
                try:
                    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                except FileNotFoundError:
                    continue
                except PermissionError:
                    # Windows denies opening a file another program holds; it is retried next run.
                    locked += 1
                    continue
                with os.fdopen(fd, "rb") as src:
                    st = os.fstat(fd)
                    if signature(st) != sig or not stat.S_ISREG(st.st_mode):
                        continue
                    item = tarfile.TarInfo(entry.logical)
                    item.size, item.mode = st.st_size, stat.S_IMODE(st.st_mode) & 0o777
                    item.mtime = st.st_mtime_ns // 10**9
                    item.pax_headers["mtime"] = format(Decimal(st.st_mtime_ns).scaleb(-9), "f")
                    reader = HashReader(src)
                    tar.addfile(item, reader)
                    if signature(os.fstat(fd)) != sig:
                        raise RuntimeError("附件在打包时变更，将在下次重试")
                record = dict(path=entry.logical, local=rel, kind=entry.kind, size=st.st_size,
                              mtime_ns=st.st_mtime_ns, sha256=reader.digest.hexdigest())
                if entry.conversation:
                    record["conversation"] = entry.conversation
                files.append(record)
    if proc.returncode:
        raise RuntimeError("加密失败")
    if not files:
        package.unlink()
        return None, locked
    manifest = dict(format=FORMAT_VERSION, pack=package.name, folder=remote_folder(product, account, month),
                    product=product, account=account, account_dir=account_dir(account), month=month,
                    device=device, platform=platform, created_at=time.time(), cipher="AES256",
                    compression="gzip", pack_key=key, pack_size=package.stat().st_size,
                    pack_sha256=file_hash(package), files=files)
    gpg.seal_manifest(manifest, Path(out_dir) / (stem + ".manifest"))
    return manifest, locked


def check_pack(package, manifest, gpg):
    """Confirm a pack matches its manifest: whole-file hash, then every member's size and hash."""
    if Path(package).stat().st_size != manifest["pack_size"] or file_hash(package) != manifest["pack_sha256"]:
        raise RuntimeError(f"包 {manifest['pack']} 与清单记录的大小或哈希不符")
    expected = {f["path"]: (f["size"], f["sha256"]) for f in manifest["files"]}
    with gpg.decrypt_with_key(manifest["pack_key"], package) as proc:
        with proc.stdout, tarfile.open(fileobj=proc.stdout, mode="r|gz") as tar:
            for member in tar:
                if not member.isfile() or member.name not in expected:
                    raise RuntimeError("归档成员与清单不符")
                size, digest = expected.pop(member.name)
                reader = HashReader(tar.extractfile(member))
                while reader.read(MIB):
                    pass
                if member.size != size or reader.digest.hexdigest() != digest:
                    raise RuntimeError("附件恢复校验失败")
            while proc.stdout.read(MIB):
                pass
    if proc.returncode or expected:
        raise RuntimeError("归档恢复校验未通过")
