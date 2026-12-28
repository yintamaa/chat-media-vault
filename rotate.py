#!/usr/bin/env python3
"""Archive QQ and WeChat attachments in independently recoverable encrypted batches."""
import argparse
import contextlib
import contextvars
from decimal import Decimal
import datetime
import fcntl
import functools
import gzip
import hashlib
import json
import os
from pathlib import Path
import queue
import random
import re
import secrets
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import uuid

import recovery
import status
import storage
import vaultformat as vf

HOME = Path.home()
WSL = recovery.WSL
# On Windows everything runs inside WSL, where bdpan is supported, and reads attachments through /mnt.
STATE = HOME / (".local/share/ChatMediaArchive" if WSL else "Library/Application Support/ChatMediaArchive")
BASE = HOME / "Library/Containers"
BDPAN = HOME / ".local/bin/bdpan"
GPG = next((p for p in ("/opt/homebrew/bin/gpg", "/usr/local/bin/gpg") if os.access(p, os.X_OK)),
           shutil.which("gpg") or "gpg")
MIB = 1024 ** 2
BATCH = 64 * MIB
LIMIT = 1000
WEEK = 7 * 86400
DIRECTORY_TIMEOUT = 45
_mac_scheduled = contextvars.ContextVar("mac_scheduled", default=False)
QQ_KINDS = ("Pic", "Video", "File", "Emoji", "Ptt")
WECHAT_KINDS = ("attach", "video", "file")
MAC_PATTERNS = [
    *(f"com.tencent.qq/Data/Library/Application Support/QQ/*/nt_data/{kind}" for kind in QQ_KINDS),
    *(f"com.tencent.xinWeChat/Data/Documents/xwechat_files/*/msg/{kind}" for kind in WECHAT_KINDS),
]
# Windows QQ NT and WeChat 4.x. Each tree lives under its own folder, recorded in windows.json.
WINDOWS_PATTERNS = [
    *(f"Tencent Files/*/nt_qq/nt_data/{kind}" for kind in QQ_KINDS),
    *(f"xwechat_files/*/msg/{kind}" for kind in WECHAT_KINDS),
]
PATTERNS = WINDOWS_PATTERNS if WSL else MAC_PATTERNS
ALL_PATTERNS = MAC_PATTERNS + WINDOWS_PATTERNS
# Format v2 archive shared by every device of one Baidu account; see docs/design/format-v2.md.
V2_ROOT = "ChatMediaArchive"


@functools.lru_cache(maxsize=None)
def windows_folders():
    try:
        folders = json.loads((STATE / "windows.json").read_text())
    except (OSError, ValueError) as exc:
        raise RuntimeError("未找到 Windows 目录配置 windows.json，请重新运行 install.py") from exc
    return {key: Path(value) for key, value in folders.items()}


def workspace():
    return storage.layout(STATE)[0]


def source_root(app_dir):
    """Return the folder that archive paths starting with app_dir are relative to."""
    if not WSL:
        return storage.layout(STATE)[1].get(app_dir, BASE)
    return windows_folders()["qq" if app_dir == "Tencent Files" else "wechat"]


def locate(rel):
    return source_root(rel.split("/", 1)[0]) / rel


@contextlib.contextmanager
def directory_deadline():
    """Bound a single read-only directory operation. Never interrupt uploads or cleanup writes."""
    if (sys.platform != "darwin" or threading.current_thread() is not threading.main_thread()
            or signal.getsignal(signal.SIGALRM) != signal.SIG_DFL
            or signal.getitimer(signal.ITIMER_REAL)[0]):
        yield
        return

    def expired(signum, frame):
        raise TimeoutError("读取目录超时。请检查归档盘和 macOS 的应用数据或可移动宗卷访问提示，再重试。")

    previous = signal.signal(signal.SIGALRM, expired)
    try:
        signal.setitimer(signal.ITIMER_REAL, DIRECTORY_TIMEOUT)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def interrupted_retry(call, attempts=5, *, inside_root=False):
    """Share one deadline across EINTR retries. Never retry a permission denial."""
    scheduled = _mac_scheduled.get()
    # Repeating an initial access can queue another macOS prompt. Only retry a
    # read below an attachment root we already enumerated in this traversal.
    if scheduled and not inside_root:
        attempts = 1
    try:
        with directory_deadline():
            for attempt in range(attempts):
                try:
                    return call()
                except InterruptedError:
                    if attempt == attempts - 1:
                        raise
                    time.sleep(0.1 * (attempt + 1))
    except (PermissionError, InterruptedError, TimeoutError):
        if scheduled:
            (STATE / status.ACCESS_PAUSE).touch(mode=0o600)
        raise


def roots():
    # glob silently skips privacy-denied directories. A partial scan must not mark the week complete.
    groups = {}
    for pattern in PATTERNS:
        prefix, suffix = pattern.split("/*/")
        base = source_root(prefix.split("/", 1)[0])
        groups.setdefault((base, base / prefix), []).append(suffix)
    for (base, parent), suffixes in groups.items():
        try:
            accounts = interrupted_retry(lambda: list(parent.iterdir()))
        except FileNotFoundError:
            continue
        except PermissionError as exc:
            hint = "请检查 WSL 对该目录的访问权限。" if WSL else "请允许 Chat Media Vault 访问其他应用的数据。"
            raise PermissionError(f"系统拒绝访问 {parent}。{hint}") from exc
        for account in accounts:
            if not account.is_dir() or account.is_symlink():
                continue
            for suffix in suffixes:
                root = account / suffix
                try:
                    st = interrupted_retry(root.stat)
                except FileNotFoundError:
                    continue
                if stat.S_ISDIR(st.st_mode) and root.resolve() == root:
                    yield base, root


def walk(root, attempts=5):
    """Yield (directory, file names) like os.walk without following links.

    macOS can interrupt a directory read inside another app's container (EINTR). Such reads
    are retried; any other error still stops the scan, because a partial scan must never
    mark the week complete.
    """
    pending = [root]
    while pending:
        directory = pending.pop()
        def read(directory=directory):
            with os.scandir(directory) as it:
                return list(it)
        entries = interrupted_retry(read, attempts, inside_root=directory != root)
        names = []
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                pending.append(entry.path)
            else:
                names.append(entry.name)
        yield directory, names


def signature(st):
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]


def candidates():
    cutoff = time.time() - 7 * 86400
    for base, root in roots():
        for directory, names in walk(root):
            for name in names:
                path = Path(directory) / name
                try:
                    st = path.lstat()
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(st.st_mode) and st.st_ctime < cutoff and st.st_mtime < cutoff:
                    yield path.relative_to(base).as_posix(), signature(st)


RECENT_PACKS = 30


# Stages a pack moves through; the first one with an active pack is shown as the worker phase.
STAGES = ("uploading", "verifying", "packing", "uploaded", "ready")
_status_lock = threading.RLock()


def load_status():
    return status.load_worker(STATE)


def update_status(change):
    """Apply change() to status.json. Status is best effort and never stops archiving."""
    with _status_lock:
        data = load_status()
        change(data)
        data.update(updated_at=time.time(), pid=os.getpid())
        staged = STATE / f".status-{os.getpid()}.json"
        try:
            staged.write_text(json.dumps(data, ensure_ascii=False))
            os.replace(staged, STATE / "status.json")
        except OSError:
            with contextlib.suppress(OSError):
                staged.unlink()


def report(**fields):
    if "phase" in fields:
        fields["phase_started_at"] = time.time()
    update_status(lambda data: data.update(fields))


def track(pack_name, stage, **info):
    """Move one pack to a stage, or drop it from the activity list when stage is None."""
    def change(data):
        acts = data.get("activities") or {}
        if stage is None:
            acts.pop(pack_name, None)
        else:
            act = acts.setdefault(pack_name, dict(name=pack_name))
            act.update(info, stage=stage, stage_started_at=time.time())
        data["activities"] = acts
        for candidate in STAGES:
            hits = [a for a in acts.values() if a["stage"] == candidate]
            if hits:
                first = min(hits, key=lambda a: a["stage_started_at"])
                data.update(phase=candidate, phase_started_at=first["stage_started_at"], current=first)
                return
        data["current"] = None
    update_status(change)


def gpg():
    return [str(GPG), "--no-options", "--homedir", str(STATE / "gnupg"), "--batch",
            "--no-symkey-cache", "--pinentry-mode", "loopback",
            "--passphrase-file", str(STATE / "recovery.key")]


def copy_hash(stream):
    digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(MIB), b""):
        digest.update(chunk)
    return digest.hexdigest()


class HashReader:
    def __init__(self, stream):
        self.stream = stream
        self.digest = hashlib.sha256()

    def read(self, size):
        chunk = self.stream.read(size)
        self.digest.update(chunk)
        return chunk


def queue_dir():
    """Packs waiting for upload or verification, oldest first by directory name."""
    folder = workspace() / "queue"
    folder.mkdir(exist_ok=True)
    legacy = workspace() / "pending"  # the single slot used by earlier versions
    if legacy.exists():
        legacy.rename(folder / "0-legacy")
    return folder


def queued():
    """Queued packs of either format: v1 items hold manifest.json, v2 items hold meta.json."""
    folder = queue_dir()
    return sorted(p for p in interrupted_retry(lambda: list(folder.iterdir()))
                  if (p / "manifest.json").exists() or (p / "meta.json").exists())


def item_size(item):
    """Bytes a queued pack will need again when it is downloaded for verification."""
    if (item / "meta.json").exists():
        meta = json.loads((item / "meta.json").read_text())
        return meta["pack_size"] + meta["manifest_size"]
    name = json.loads((item / "manifest.json").read_text())[0]
    return (item / name).stat().st_size


def platform():
    return "win" if WSL else "mac"


def device_id():
    """This installation's short label in v2 pack names, created once and kept beside the index."""
    path = STATE / "device-id"
    with contextlib.suppress(FileExistsError), path.open("x") as out:
        out.write(vf.new_device_id(platform()) + "\n")
    value = path.read_text().strip()
    if not re.fullmatch(r"(mac|win)[0-9a-f]{4}", value):
        raise RuntimeError(f"设备编号文件 {path} 内容无效")
    return value


def v2_gpg():
    return vf.GPG(GPG, STATE / "gnupg", STATE / "recovery.key")


# Accounts whose files are archived but never deleted locally: QQ's shared "global" folder
# holds the app's own resources (system emoji and the like), not chat attachments.
KEEP_LOCAL = {("qq", "global")}
# Kinds the chat app keeps using as a library rather than as old messages: deleting stickers
# empties QQ's sticker panels (favourites, store stickers, base emoji), so they stay local.
KEEP_LOCAL_KINDS = {"sticker"}


def ensure_v2_tables(db):
    """Create the v2 index. Pack names repeat across account folders, so a pack is (folder, name)."""
    db.execute("CREATE TABLE IF NOT EXISTS v2_files(path TEXT PRIMARY KEY,sig TEXT,sha TEXT,pack TEXT,folder TEXT)")
    columns = "name TEXT,folder TEXT,size INTEGER,digest TEXT,manifest_size INTEGER,manifest_digest TEXT,verified_at REAL"
    old = db.execute("SELECT sql FROM sqlite_master WHERE name='v2_packs'").fetchone()
    if old and "PRIMARY KEY(folder,name)" not in old[0]:
        # The first v2 index keyed packs by name alone, so same-named packs overwrote each other.
        with db:
            db.execute("ALTER TABLE v2_packs RENAME TO v2_packs_by_name")
            db.execute(f"CREATE TABLE v2_packs({columns},PRIMARY KEY(folder,name))")
            db.execute("INSERT INTO v2_packs SELECT name,folder,size,digest,manifest_size,manifest_digest,verified_at "
                       "FROM v2_packs_by_name")
            db.execute("DROP TABLE v2_packs_by_name")
    db.execute(f"CREATE TABLE IF NOT EXISTS v2_packs({columns},PRIMARY KEY(folder,name))")


class Sequencer:
    """Hand out pack sequence numbers that are free in each cloud folder.

    bdpan renames an upload whose name is taken, so a reused number would fail its read-back
    on every run. Numbers already in the index, in the queue, or in the cloud folder are skipped.
    """

    def __init__(self, db, device):
        self.db, self.device, self.taken = db, device, {}

    def _load(self, folder):
        names = {row[0] for row in self.db.execute("SELECT name FROM v2_packs WHERE folder=?", (folder,))}
        for item in queued():
            if (item / "meta.json").exists():
                meta = json.loads((item / "meta.json").read_text())
                if meta["folder"] == folder:
                    names.add(meta["pack"])
        try:
            names.update(row["server_filename"] for row in list_remote(V2_ROOT + "/" + folder))
        except RuntimeError:
            pass  # a folder that does not exist yet; an unreadable one still fails safely at read-back
        return {name.rsplit(".", 1)[0] for name in names}

    def next(self, folder, product, month):
        if folder not in self.taken:
            self.taken[folder] = self._load(folder)
        seq = vf.next_sequence(self.taken[folder], product, month, self.device)
        self.taken[folder].add(vf.pack_stem(product, month, self.device, seq))
        return seq


def pack(batch):
    """Encrypt the batch into a queued pack. Return (pack folder or None, files locked by another program)."""
    locked = 0
    started = time.time()
    filename = f"chat-{uuid.uuid4().hex}.tar.gz.gpg"
    track(filename, "packing", files=len(batch), bytes=sum(sig[2] for _, sig in batch), started_at=started)
    with tempfile.TemporaryDirectory(dir=workspace(), prefix="build-") as tmp:
        work = Path(tmp) / "item"
        work.mkdir()
        rows = []
        cmd = gpg() + ["--cipher-algo", "AES256", "--compress-algo", "none",
                       "--output", str(work / filename), "--symmetric"]
        with subprocess.Popen(cmd, stdin=subprocess.PIPE) as proc:
            with proc.stdin, gzip.GzipFile(fileobj=proc.stdin, mode="wb", compresslevel=1) as gz, \
                    tarfile.open(fileobj=gz, mode="w|") as tar:
                for rel, sig in batch:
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
                        item = tarfile.TarInfo(rel)
                        item.size, item.mode = st.st_size, stat.S_IMODE(st.st_mode) & 0o777
                        item.mtime = st.st_mtime_ns // 10**9
                        item.pax_headers["mtime"] = format(Decimal(st.st_mtime_ns).scaleb(-9), "f")
                        reader = HashReader(src)
                        tar.addfile(item, reader)
                        if signature(os.fstat(fd)) != sig:
                            raise RuntimeError("附件在打包时变更，将在下次重试")
                        rows.append([rel, sig, reader.digest.hexdigest()])
            if proc.wait():
                raise RuntimeError("加密失败")
        if not rows:
            track(filename, None)
            return None, locked
        (work / "manifest.json").write_text(json.dumps([filename, rows], ensure_ascii=False))
        timing = dict(started_at=started, pack_seconds=round(time.time() - started, 1))
        (work / "timing.json").write_text(json.dumps(timing))
        item = queue_dir() / f"{time.time_ns():020d}-{uuid.uuid4().hex[:8]}"
        work.rename(item)
    track(filename, "ready", files=len(rows), bytes=sum(sig[2] for _, sig, _ in rows), **timing)
    return item, locked


def pack_v2(group, rows, sequencer, device):
    """Seal one v2 batch into a queued pack. Return (pack folder or None, files locked by another program)."""
    product, account, month = group
    folder = vf.remote_folder(product, account, month)
    seq = sequencer.next(folder, product, month)
    name = vf.pack_stem(product, month, device, seq) + ".pack"
    started = time.time()
    track(name, "packing", files=len(rows), bytes=sum(sig[2] for _, sig, _ in rows), started_at=started)
    with tempfile.TemporaryDirectory(dir=workspace(), prefix="build-") as tmp:
        work = Path(tmp) / "item"
        work.mkdir()
        manifest, locked = vf.seal(group, rows, locate, signature, v2_gpg(), work, device, seq, platform())
        if manifest is None:
            track(name, None)
            return None, locked
        sigs = {rel: sig for rel, sig, _ in rows}
        manifest_name = name[:-len(".pack")] + ".manifest"
        meta = dict(version=2, folder=folder, pack=name, manifest=manifest_name,
                    pack_size=manifest["pack_size"], pack_sha256=manifest["pack_sha256"],
                    manifest_size=(work / manifest_name).stat().st_size,
                    manifest_sha256=vf.file_hash(work / manifest_name),
                    rows=[[f["local"], sigs[f["local"]], f["sha256"]] for f in manifest["files"]])
        (work / "meta.json").write_text(json.dumps(meta, ensure_ascii=False))
        timing = dict(started_at=started, pack_seconds=round(time.time() - started, 1))
        (work / "timing.json").write_text(json.dumps(timing))
        item = queue_dir() / f"{time.time_ns():020d}-{uuid.uuid4().hex[:8]}"
        work.rename(item)
    track(name, "ready", files=len(meta["rows"]), bytes=sum(sig[2] for _, sig, _ in meta["rows"]), **timing)
    return item, locked


# Pauses before retrying a transfer that failed for a reason other than authorisation.
# Baidu rate-limits long runs with intermittent HTTP 403 (errno 20013) that can last minutes.
RETRY_DELAYS = (10, 30, 120, 300)
MISSING = re.compile(r"错误码 -9|errno=-9")


class DriveError(RuntimeError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def transfer(*args):
    """Run a bdpan upload or download, retrying transient failures."""
    for delay in (*RETRY_DELAYS, None):
        try:
            return drive(*args)
        except (DriveError, subprocess.TimeoutExpired) as exc:
            # A status such as authorization_required needs the user; retrying cannot help.
            if delay is None or getattr(exc, "status", None):
                raise
            print(f"bdpan {args[0]} 失败，{delay} 秒后重试：{exc}", flush=True)
            time.sleep(delay)


def drive(*args):
    cli = [BDPAN, *args, "--json", "--no-check-update", "--auth-flow", "cli",
           "--skill-name", "baidu-drive", "--skill-version", "v1.7.8"]
    result = subprocess.run(cli, stdin=subprocess.DEVNULL, capture_output=True, timeout=3600)
    try:
        reply = json.loads(result.stdout)
    except ValueError:
        raise DriveError(f"bdpan {args[0]} 返回无效响应，退出码 {result.returncode}") from None
    if isinstance(reply, list) and args[0] == "ls" and not result.returncode:
        return reply
    if not isinstance(reply, dict):
        raise DriveError(f"bdpan {args[0]} 返回意外的 JSON 格式，退出码 {result.returncode}")
    if result.returncode or reply.get("code", 0) != 0:
        data = reply.get("data") or {}
        status = data.get("status") if isinstance(data, dict) else None
        reason = status or reply.get("code", result.returncode)
        detail = reply.get("error") or reply.get("message")
        detail = detail if isinstance(detail, str) else ""
        # bdpan's own text (for example a missing path) is what tells one failure from another.
        message = f"bdpan {args[0]} 未完成 ({reason})" + (f"：{detail}" if detail else "")
        if not status and MISSING.search(detail):
            status = "not_found"  # retrying cannot make a missing path appear
        raise DriveError(message, status)
    return reply


def prepare_v2(db, device):
    with (STATE / "bind.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        bind_v2(db, device)


def bind_v2(db, device):
    """Create the shared v2 root on first use, then confirm it and this device's marker on every run.

    The per-device marker detects a switch to another Baidu account, as the v1 marker does,
    without devices overwriting each other's file.
    """
    marker = STATE / "archive-id.txt"
    with contextlib.suppress(FileExistsError), marker.open("x") as out:
        out.write(uuid.uuid4().hex)
    name = device + ".txt"
    if not db.execute("SELECT value FROM meta WHERE key='bound_v2'").fetchone():
        drive("ls", "--limit", "1")
        try:
            names = {row["server_filename"] for row in list_remote(V2_ROOT)}
        except RuntimeError:
            drive("mkdir", V2_ROOT)
            names = set()
        with tempfile.TemporaryDirectory() as tmp:
            if "FORMAT" not in names:
                staged = Path(tmp) / "FORMAT"
                staged.write_bytes(vf.format_marker())
                drive("upload", str(staged), V2_ROOT + "/FORMAT")
        drive("upload", str(marker), f"{V2_ROOT}/devices/{name}")
    with tempfile.TemporaryDirectory() as tmp:
        transfer("download", V2_ROOT + "/FORMAT", tmp)
        try:
            version = json.loads((Path(tmp) / "FORMAT").read_text()).get("format")
        except (OSError, ValueError, AttributeError):
            version = None
        if version != vf.FORMAT_VERSION:
            raise RuntimeError(f"网盘中的 {V2_ROOT} 格式版本为 {version}，与本程序不符，请先更新程序")
        download(V2_ROOT + "/devices", name, Path(tmp), hashlib.sha256(marker.read_bytes()).hexdigest())
    with db:
        db.execute("INSERT OR IGNORE INTO meta VALUES('bound_v2','1')")


def prepare_remote(db, remote):
    # Key backup can bind the same vault concurrently with the media worker.
    with (STATE / "bind.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        bind_remote(db, remote)


def bind_remote(db, remote):
    # A small readback checks write access and account continuity.
    marker = STATE / "archive-id.txt"
    if not marker.exists():
        with marker.open("x") as out:
            out.write(uuid.uuid4().hex)
    bound = db.execute("SELECT value FROM meta WHERE key='bound'").fetchone()
    if not bound:
        drive("ls", "--limit", "1")
        try:
            drive("mkdir", remote)
        except RuntimeError:
            drive("ls", remote, "--limit", "1")
        drive("upload", str(marker), remote + "/" + marker.name)
    with tempfile.TemporaryDirectory() as tmp:
        download(remote, marker.name, Path(tmp), hashlib.sha256(marker.read_bytes()).hexdigest())
    with db:
        db.execute("INSERT OR IGNORE INTO meta VALUES('bound','1')")


def ensure_pack_table(db):
    # Encrypted size of each verified pack, so cleanup can check the cloud copy from metadata.
    db.execute("CREATE TABLE IF NOT EXISTS packs(name TEXT PRIMARY KEY,size INTEGER,digest TEXT,verified_at REAL)")
    # Attachments whose cloud pack was lost after their local original had been cleaned up.
    db.execute("CREATE TABLE IF NOT EXISTS lost_files(path TEXT PRIMARY KEY,pack TEXT,detected_at REAL)")


class DigestMismatch(RuntimeError):
    pass


def list_remote(folder):
    """Every entry of a cloud folder; a listing that cannot be read raises instead of coming back short."""
    offset = 0
    while True:
        rows = transfer("ls", folder, "--start", str(offset), "--limit", "1000")
        if not isinstance(rows, list):
            raise RuntimeError("无法读取网盘目录列表")
        yield from rows
        if len(rows) < 1000:
            return
        offset += len(rows)


def check_contents(package, rows):
    expected = {rel: (sig[2], digest) for rel, sig, digest in rows}
    with subprocess.Popen(gpg() + ["--decrypt", str(package)], stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as proc:
        with proc.stdout, tarfile.open(fileobj=proc.stdout, mode="r|gz") as tar:
            for member in tar:
                if not member.isfile() or member.name not in expected:
                    raise RuntimeError("归档成员与清单不符")
                size, digest = expected.pop(member.name)
                if member.size != size or copy_hash(tar.extractfile(member)) != digest:
                    raise RuntimeError("附件恢复校验失败")
            while proc.stdout.read(MIB):
                pass
        if proc.wait() or expected:
            raise RuntimeError("归档恢复校验未通过")


def download(remote, name, directory, digest):
    package = directory / name
    for delay in (*RETRY_DELAYS, None):
        with contextlib.suppress(FileNotFoundError):
            package.unlink()  # never let a partial earlier attempt pass for the download
        transfer("download", remote + "/" + name, str(directory))
        with package.open("rb") as src:
            if copy_hash(src) == digest:
                return package
        if delay is None:
            raise DigestMismatch("网盘回下载的文件校验失败")
        print(f"回下载的 {name} 校验不符，{delay} 秒后重新下载", flush=True)
        time.sleep(delay)


def job_entry(item, name, rows, began):
    try:
        timing = json.loads((item / "timing.json").read_text())
    except (OSError, ValueError):
        timing = {}  # packs from earlier versions have no packing time
    return dict(name=name, files=len(rows), bytes=sum(sig[2] for _, sig, _ in rows),
                started_at=timing.get("started_at", began), pack_seconds=timing.get("pack_seconds"))


def upload_item(item, remote):
    return upload_v2(item) if (item / "meta.json").exists() else upload(item, remote)


def verify_job(job, remote, db):
    return verify_v2(job, db) if job.get("meta") else verify(job, remote, db)


def upload(item, remote):
    name, rows = json.loads((item / "manifest.json").read_text())
    with (item / name).open("rb") as src:
        digest = copy_hash(src)
    began = time.time()
    job = dict(item=item, name=name, rows=rows, digest=digest, size=(item / name).stat().st_size,
               entry=job_entry(item, name, rows, began))
    track(name, "uploading", **job["entry"])
    transfer("upload", str(item / name), remote + "/" + name)
    job["entry"]["upload_seconds"] = round(time.time() - began, 1)
    return job


def upload_v2(item):
    meta = json.loads((item / "meta.json").read_text())
    began = time.time()
    job = dict(item=item, name=meta["pack"], rows=meta["rows"], meta=meta,
               size=meta["pack_size"] + meta["manifest_size"], entry=job_entry(item, meta["pack"], meta["rows"], began))
    track(meta["pack"], "uploading", **job["entry"])
    folder = V2_ROOT + "/" + meta["folder"]
    # The pack goes first, so a manifest in the cloud always has its pack beside it.
    transfer("upload", str(item / meta["pack"]), folder + "/" + meta["pack"])
    transfer("upload", str(item / meta["manifest"]), folder + "/" + meta["manifest"])
    job["entry"]["upload_seconds"] = round(time.time() - began, 1)
    return job


def verify_v2(job, db):
    """Read a v2 pack and its manifest back, open the manifest, check every member, then index it."""
    meta, name = job["meta"], job["name"]
    folder = V2_ROOT + "/" + meta["folder"]
    began = time.time()
    track(name, "verifying", **job["entry"])
    with tempfile.TemporaryDirectory(dir=workspace(), prefix="verify-") as tmp:
        package = download(folder, meta["pack"], Path(tmp), meta["pack_sha256"])
        sealed = download(folder, meta["manifest"], Path(tmp), meta["manifest_sha256"])
        gpg = v2_gpg()
        manifest = gpg.open_manifest(sealed)
        if manifest["pack"] != meta["pack"] or manifest["pack_sha256"] != meta["pack_sha256"]:
            raise RuntimeError(f"云端清单 {meta['manifest']} 与本地记录不符")
        vf.check_pack(package, manifest, gpg)
    ensure_v2_tables(db)
    with db:
        db.executemany("INSERT OR REPLACE INTO v2_files VALUES(?,?,?,?,?)",
                       [(rel, json.dumps(sig), sha, name, meta["folder"]) for rel, sig, sha in meta["rows"]])
        db.execute("INSERT OR REPLACE INTO v2_packs VALUES(?,?,?,?,?,?,?)",
                   (name, meta["folder"], meta["pack_size"], meta["pack_sha256"], meta["manifest_size"],
                    meta["manifest_sha256"], time.time()))
    finish_job(job, began)


def verify(job, remote, db):
    """Read the pack back and index its files. Only verified packs reach the index."""
    name, rows, digest = job["name"], job["rows"], job["digest"]
    began = time.time()
    track(name, "verifying", **job["entry"])
    with tempfile.TemporaryDirectory(dir=workspace(), prefix="verify-") as tmp:
        package = download(remote, name, Path(tmp), digest)
        check_contents(package, rows)
    ensure_pack_table(db)
    with db:
        db.executemany("INSERT OR REPLACE INTO files VALUES(?,?,?,?,?)",
                       [(rel, json.dumps(sig), sha, name, digest) for rel, sig, sha in rows])
        db.execute("INSERT OR REPLACE INTO packs VALUES(?,?,?,?)", (name, job["size"], digest, time.time()))
    finish_job(job, began)


def finish_job(job, began):
    """Retire a verified queue item and record it on the dashboard."""
    name, rows = job["name"], job["rows"]
    retired = workspace() / ("done-" + uuid.uuid4().hex)
    job["item"].rename(retired)
    shutil.rmtree(retired)
    finished = time.time()

    def change(data):
        entry = dict(job["entry"], verify_seconds=round(finished - began, 1), finished_at=finished,
                     run_started_at=data.get("run_started_at"))
        run = data.get("run") or {}
        run.update(packs=run.get("packs", 0) + 1, files=run.get("files", 0) + len(rows),
                   bytes=run.get("bytes", 0) + entry["bytes"])
        data.update(run=run, recent_packs=((data.get("recent_packs") or []) + [entry])[-RECENT_PACKS:])
    update_status(change)
    track(name, None)
    print(f"已从网盘取回并校验 {len(rows)} 个附件，归档 {name}", flush=True)


def finish(db, remote):
    """Upload and verify every queued pack in turn on the calling thread."""
    for item in queued():
        verify_job(upload_item(item, remote), remote, db)


def connect():
    work = workspace()
    if work != STATE:
        return sqlite3.connect((work / "index.sqlite").as_uri() + "?mode=rw", uri=True, timeout=60)
    return sqlite3.connect(work / "index.sqlite", timeout=60)


DONE = object()


def concurrent_verify_setting():
    """Current dashboard switch; read before each pack so a change applies mid-run."""
    try:
        value = json.loads((STATE / "config.json").read_text()).get("concurrent_verify", False)
    except (OSError, ValueError, AttributeError):
        return False
    return value is True


class Pipeline:
    """Upload queued packs on a worker thread while the caller packs the next one.

    With concurrent verification, a second thread reads back and checks each uploaded
    pack while the next one uploads. Either way a pack reaches the index only after its
    read-back check passes, and a failure stops the run with unfinished packs left in
    the queue for the next run.

    concurrent_verify=None follows config.json pack by pack, so the dashboard switch
    takes effect without restarting the run.
    """

    def __init__(self, remote, concurrent_verify=None, retention_days=None):
        self.remote = remote
        self.concurrent = concurrent_verify
        # With local cleanup on, each v2 pack's old originals go as soon as its read-back passes.
        self.retention_days = retention_days
        self.ready = queue.Queue(maxsize=1)
        self.uploaded = queue.Queue(maxsize=1)
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.error = None
        self.inflight = 0
        self.threads = [threading.Thread(target=self._uploader, name="upload", daemon=True),
                        threading.Thread(target=self._verifier, name="verify", daemon=True)]
        for thread in self.threads:
            thread.start()

    def _concurrent(self):
        return concurrent_verify_setting() if self.concurrent is None else self.concurrent

    def reserved(self):
        """Disk space promised to read-back downloads of packs not yet verified."""
        with self.lock:
            return self.inflight

    def room_for(self, needed):
        """Whether needed bytes are free, waiting for packs in flight to release space first."""
        while True:
            self.check()
            reserved = self.reserved()
            if shutil.disk_usage(workspace()).free - reserved >= needed:
                return True
            if not reserved:
                return False
            self.stop.wait(1)

    def submit(self, item):
        size = item_size(item)
        with self.lock:
            self.inflight += size
        self._put(self.ready, item)
        self.check()

    def close(self):
        self._put(self.ready, DONE)
        for thread in self.threads:
            thread.join()
        self.check()

    def abort(self):
        # Let a transfer already under way finish, so its progress is kept and nothing is half done.
        self.stop.set()
        for thread in self.threads:
            thread.join()

    def check(self):
        if self.error is not None:
            raise self.error

    def _fail(self, exc):
        with self.lock:
            if self.error is None:
                self.error = exc
        self.stop.set()

    def _put(self, box, value):
        while not self.stop.is_set():
            try:
                box.put(value, timeout=0.5)
                return True
            except queue.Full:
                continue
        return False

    def _get(self, box):
        while not self.stop.is_set():
            try:
                return box.get(timeout=0.5)
            except queue.Empty:
                continue
        return DONE

    def _verified(self, job, db):
        try:
            verify_job(job, self.remote, db)
            if self.retention_days is not None and job.get("meta"):
                clean_verified(job, self.retention_days)
            with self.lock:
                self.inflight -= job["size"]
        finally:
            job["done"].set()

    def _uploader(self):
        # Every pack is verified by the one verifier thread, in upload order. In serial mode the
        # uploader waits for that check before the next upload, so turning the switch off never
        # leaves two read-backs running at once.
        try:
            while True:
                item = self._get(self.ready)
                if item is DONE:
                    break
                job = upload_item(item, self.remote)
                job["done"] = threading.Event()
                track(job["name"], "uploaded")  # done uploading, waiting for the verifier
                if not self._put(self.uploaded, job):
                    break
                if not self._concurrent():
                    while not job["done"].wait(0.5):
                        if self.stop.is_set():
                            return
        except BaseException as exc:
            self._fail(exc)
        finally:
            self._put(self.uploaded, DONE)

    def _verifier(self):
        db = None
        try:
            db = connect()
            while True:
                job = self._get(self.uploaded)
                if job is DONE:
                    break
                self._verified(job, db)
        except BaseException as exc:
            self._fail(exc)
        finally:
            if db is not None:
                db.close()


# Packs fully downloaded and hashed in each cleanup run, as an ongoing check of cloud contents.
PRUNE_SAMPLE = 2


def delete_original(path, sig, sha):
    """Delete one local original only if it is still exactly the archived file. Return whether it was deleted."""
    try:
        with path.open("rb") as src:
            if signature(os.fstat(src.fileno())) == sig and copy_hash(src) == sha:
                if signature(path.lstat()) == sig:
                    path.unlink()
                    return True
    except (FileNotFoundError, PermissionError):
        pass  # a file the chat app holds open on Windows stays until a later run
    return False


def removable(rel, sig, cutoff_ns, allow):
    """The local path of an archived file old enough to clean up, or None."""
    if max(sig[3:]) >= cutoff_ns:
        return None
    entry = vf.classify(rel)
    if (entry.product, entry.account) in KEEP_LOCAL or entry.kind in KEEP_LOCAL_KINDS:
        return None
    path = locate(rel)
    if not any(r in path.parents for r in allow) or path.resolve() != path:
        return None
    return path


def record_cleanup(files, size):
    if not files:
        return

    def change(data):
        run = data.get("run") or {}
        run.update(cleaned_files=run.get("cleaned_files", 0) + files,
                   cleaned_bytes=run.get("cleaned_bytes", 0) + size)
        data["run"] = run
    update_status(change)


def clean_verified(job, days):
    """Delete the old originals of a v2 pack whose read-back has just passed.

    The pack was downloaded and every member compared moments ago, so no further cloud
    check is needed; each original must still match the archived size, times and hash.
    """
    cutoff_ns = int((time.time() - days * 86400) * 1e9)
    allow = tuple(root for _, root in roots())
    files = size = 0
    for rel, sig, sha in job["rows"]:
        path = removable(rel, sig, cutoff_ns, allow)
        if path and delete_original(path, sig, sha):
            files += 1
            size += sig[2]
    record_cleanup(files, size)
    if files:
        print(f"已清理 {job['name']} 中 {files} 个本机原件，{size / 1e6:.1f} MB", flush=True)


def prune_v2(db, days):
    """Delete local originals older than days that earlier runs archived in v2.

    Before deleting, one listing of each affected cloud folder confirms every pack and its
    manifest still exist with the recorded sizes, and a few randomly chosen packs are
    downloaded again and hashed. A pack that is missing or changed keeps its local files,
    which leave the index so the next run archives them again.
    """
    ensure_v2_tables(db)
    cutoff_ns = int((time.time() - days * 86400) * 1e9)
    allow = tuple(root for _, root in roots())
    by_pack = {}
    for rel, raw, sha, name, folder in db.execute("SELECT * FROM v2_files"):
        sig = json.loads(raw)
        path = removable(rel, sig, cutoff_ns, allow)
        if path is None:
            continue
        try:
            if signature(path.lstat()) == sig:
                by_pack.setdefault((name, folder), []).append((path, sig, sha))
        except FileNotFoundError:
            pass
    if not by_pack:
        return
    recorded = {(name, folder): (size, digest, msize) for name, folder, size, digest, msize in
                db.execute("SELECT name, folder, size, digest, manifest_size FROM v2_packs")}
    listings, lost = {}, []
    for name, folder in list(by_pack):
        if folder not in listings:
            listings[folder] = {row["server_filename"]: row.get("size") for row in list_remote(V2_ROOT + "/" + folder)
                                if not row.get("isdir")}
        size, _, msize = recorded.get((name, folder), (None, None, None))
        manifest = name[:-len(".pack")] + ".manifest"
        listing = listings[folder]
        if size is None or listing.get(name) != size or listing.get(manifest) != msize:
            lost.append((name, folder))
            del by_pack[(name, folder)]
    damaged = False
    for name, folder in random.sample(sorted(by_pack), min(PRUNE_SAMPLE, len(by_pack))):
        with tempfile.TemporaryDirectory(dir=workspace(), prefix="verify-") as tmp:
            try:
                download(V2_ROOT + "/" + folder, name, Path(tmp), recorded[(name, folder)][1])
            except DigestMismatch:
                lost.append((name, folder))  # a pack that fails its hash is lost; no original is deleted this run
                damaged = True
    unrecoverable = forget_v2_packs(db, lost)
    files = size = 0
    if not damaged:
        for rows in by_pack.values():
            for path, sig, sha in rows:
                if delete_original(path, sig, sha):
                    files += 1
                    size += sig[2]
    record_cleanup(files, size)
    if files:
        print(f"已清理 {files} 个早先归档的本机原件，{size / 1e9:.2f} GB", flush=True)
    if lost:
        message = f"网盘中有 {len(lost)} 个包或清单缺失、损坏，相关本机附件未清理，将在下次运行时重新归档"
        if unrecoverable:
            message += f"；其中 {unrecoverable} 个附件的本机原件此前已清理，无法再恢复，已记入 lost_files 表"
        raise RuntimeError(message)


def forget_v2_packs(db, packs):
    """Drop lost (name, folder) packs from the index so surviving originals are archived again.

    Return how many of their attachments have no local original left.
    """
    unrecoverable = []
    for name, folder in packs:
        for rel, raw in db.execute("SELECT path, sig FROM v2_files WHERE pack=? AND folder=?", (name, folder)).fetchall():
            try:
                alive = signature(locate(rel).lstat()) == json.loads(raw)
            except FileNotFoundError:
                alive = False
            if not alive:
                unrecoverable.append((rel, name, time.time()))
    ensure_pack_table(db)
    with db:
        db.executemany("INSERT OR REPLACE INTO lost_files VALUES(?,?,?)", unrecoverable)
        db.executemany("DELETE FROM v2_files WHERE pack=? AND folder=?", packs)
        db.executemany("DELETE FROM v2_packs WHERE name=? AND folder=?", packs)
    return len(unrecoverable)


def reindex_v2(db):
    """Add index entries for cloud v2 packs of this device that the index does not know.

    Each manifest is opened and its pack's listed size checked; attachments whose local
    original still matches the recorded hash are indexed with their current signature, so
    they are neither archived again nor left out of cleanup. Return (packs, files) added.
    """
    ensure_v2_tables(db)
    known = set(db.execute("SELECT folder, name FROM v2_packs"))
    gpg, device, added_packs, added_files = v2_gpg(), device_id(), 0, 0

    def subfolders(path):
        return sorted(r["server_filename"] for r in list_remote(V2_ROOT + "/" + path) if r.get("isdir"))

    for product in subfolders("data"):
        for account in subfolders(f"data/{product}"):
            for month in subfolders(f"data/{product}/{account}"):
                folder = f"data/{product}/{account}/{month}"
                rows = {r["server_filename"]: r.get("size") for r in list_remote(V2_ROOT + "/" + folder)
                        if not r.get("isdir")}
                for name in sorted(rows):
                    manifest_name = name[:-len(".pack")] + ".manifest"
                    if (not name.endswith(".pack") or manifest_name not in rows or (folder, name) in known
                            or f"_{device}_p" not in name):
                        continue
                    with tempfile.TemporaryDirectory(dir=workspace(), prefix="verify-") as tmp:
                        transfer("download", f"{V2_ROOT}/{folder}/{manifest_name}", tmp)
                        sealed = Path(tmp) / manifest_name
                        manifest = gpg.open_manifest(sealed)
                        manifest_digest = vf.file_hash(sealed)
                    if manifest["pack"] != name or manifest["pack_size"] != rows[name]:
                        raise RuntimeError(f"{folder}/{name} 与其清单不符，未加入索引")
                    entries = []
                    for f in manifest["files"]:
                        path = locate(f["local"])
                        try:
                            if path.resolve() == path and vf.file_hash(path) == f["sha256"]:
                                entries.append((f["local"], json.dumps(signature(path.lstat())), f["sha256"], name, folder))
                        except (FileNotFoundError, PermissionError):
                            pass
                    with db:
                        db.executemany("INSERT OR REPLACE INTO v2_files VALUES(?,?,?,?,?)", entries)
                        db.execute("INSERT OR REPLACE INTO v2_packs VALUES(?,?,?,?,?,?,NULL)",
                                   (name, folder, manifest["pack_size"], manifest["pack_sha256"], rows[manifest_name],
                                    manifest_digest))
                    added_packs += 1
                    added_files += len(entries)
    return added_packs, added_files


def prune(db, remote, days):
    """Delete local originals older than days whose cloud pack is confirmed.

    Each pack was downloaded and checked when it was archived. Before deleting, one cloud
    listing confirms every affected pack still exists with its recorded size, and a few
    randomly chosen packs are downloaded again and hashed. A pack that is missing or has
    changed keeps its local files, which leave the index so the next run archives them again.
    """
    ensure_pack_table(db)
    cutoff_ns = int((time.time() - days * 86400) * 1e9)
    by_package = {}
    allow = tuple(root for _, root in roots())
    for rel, raw, sha, name, digest in db.execute("SELECT * FROM files"):
        path = locate(rel)
        if not any(r in path.parents for r in allow) or path.resolve() != path:
            continue
        sig = json.loads(raw)
        if max(sig[3:]) >= cutoff_ns:
            continue
        try:
            if signature(path.lstat()) == sig:
                by_package.setdefault((name, digest), []).append((path, sig, sha))
        except FileNotFoundError:
            pass
    if not by_package:
        return
    listing = {row["server_filename"]: row for row in list_remote(remote) if not row.get("isdir")}
    recorded = dict(db.execute("SELECT name, size FROM packs"))
    lost, backfill = [], []
    for name, digest in list(by_package):
        row, size = listing.get(name), recorded.get(name)
        if row is None or (size is not None and row.get("size") != size):
            lost.append(name)
            del by_package[(name, digest)]
        elif size is None:
            # Packs from before sizes were recorded were checked by download when archived.
            backfill.append((name, row.get("size"), digest))
    with db:
        db.executemany("INSERT OR IGNORE INTO packs VALUES(?,?,?,NULL)", backfill)
    damaged = False
    for name, digest in random.sample(sorted(by_package), min(PRUNE_SAMPLE, len(by_package))):
        with tempfile.TemporaryDirectory(dir=workspace(), prefix="verify-") as tmp:
            try:
                download(remote, name, Path(tmp), digest)
            except DigestMismatch:
                # A pack that fails its hash is lost, and no original is deleted this run.
                lost.append(name)
                damaged = True
    unrecoverable = forget_packs(db, lost)
    if damaged:
        by_package = {}
    for (name, digest), rows in by_package.items():
        for path, sig, sha in rows:
            try:
                with path.open("rb") as src:
                    if signature(os.fstat(src.fileno())) == sig and copy_hash(src) == sha:
                        if signature(path.lstat()) == sig:
                            path.unlink()
            except (FileNotFoundError, PermissionError):
                # A file the chat app holds open on Windows stays until a later run.
                continue
    if lost:
        message = f"网盘中有 {len(lost)} 个包缺失或损坏，相关本机附件未清理，将在下次运行时重新归档"
        if unrecoverable:
            message += f"；其中 {unrecoverable} 个附件的本机原件此前已清理，无法再恢复，已记入 lost_files 表"
        raise RuntimeError(message)


def forget_packs(db, names):
    """Drop lost packs from the index so their surviving originals are archived again.

    Members whose local original is already gone cannot be archived again; they move to
    lost_files instead of disappearing. Return how many such attachments were found.
    """
    unrecoverable = []
    for name in names:
        for rel, raw in db.execute("SELECT path, sig FROM files WHERE pack=?", (name,)).fetchall():
            try:
                alive = signature(locate(rel).lstat()) == json.loads(raw)
            except FileNotFoundError:
                alive = False
            if not alive:
                unrecoverable.append((rel, name, time.time()))
    with db:
        db.executemany("INSERT OR REPLACE INTO lost_files VALUES(?,?,?)", unrecoverable)
        db.executemany("DELETE FROM files WHERE pack=?", [(name,) for name in names])
    return len(unrecoverable)


def backup_key(db, remote):
    path, passpath = recovery.verify_or_upload(STATE, remote, GPG, drive, download)
    with db:
        db.execute("INSERT OR REPLACE INTO meta VALUES('verified_key_copy',?)", (path,))
        if passpath:
            db.execute("INSERT OR REPLACE INTO meta VALUES('verified_passphrase_copy',?)", (passpath,))
    if passpath:
        print("已使用网盘托管的口令恢复并核对密钥。", flush=True)
    print(f"密钥已从网盘取回并通过解密校验：{path}", flush=True)


def archived(db, rel, sig, table="files"):
    row = db.execute(f"SELECT sig FROM {table} WHERE path=?", (rel,)).fetchone()
    return bool(row) and json.loads(row[0]) == sig


def archived_after_remount(db, rel, sig):
    """Rebind a v2 index entry only after verifying this file on its configured external volume."""
    row = db.execute("SELECT sig,sha FROM v2_files WHERE path=?", (rel,)).fetchone()
    if not row:
        return False
    old = json.loads(row[0])
    if old == sig:
        return True
    if WSL or old[0] == sig[0] or old[1:] != sig[1:]:
        return False
    base = source_root(rel.split("/", 1)[0])
    path = base / rel
    if base == BASE or not path.is_relative_to(base) or path.resolve() != path:
        return False
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as stream:
            before = os.fstat(stream.fileno())
            if (not stat.S_ISREG(before.st_mode) or signature(before) != sig
                    or copy_hash(stream) != row[1] or signature(path.lstat()) != sig):
                return False
    except FileNotFoundError:
        return False
    return db.execute("UPDATE v2_files SET sig=? WHERE path=? AND sig=? AND sha=?",
                      (json.dumps(sig), rel, *row)).rowcount == 1


def rotate(db, force):
    config = json.loads((STATE / "config.json").read_text())
    days = config["local_retention_days"]
    if days is not None and (type(days) is not int or days < 7):
        raise ValueError("local_retention_days 应为 null 或至少 7 天")
    # The v2 migration re-archives everything; until a v2 run completes, hourly checks resume it.
    last = db.execute("SELECT value FROM meta WHERE key='completed_v2'").fetchone()
    if not force and last and time.time() - float(last[0]) < WEEK:
        print("本周归档已完成")
        if load_status().get("state") != "idle":
            report(state="idle", phase="done", current=None, error=None)
        return
    remote = "ChatMediaArchive-" + config["archive_id"]
    concurrent_verify = config.get("concurrent_verify", False)
    if type(concurrent_verify) is not bool:
        raise ValueError("concurrent_verify 应为 true 或 false")
    report(state="running", phase="binding", run_started_at=time.time(), current=None, error=None,
           activities={}, run=dict(packs=0, files=0, bytes=0, deferred=0), scan=None)
    ensure_v2_tables(db)
    device = device_id()
    prepare_v2(db, device)
    report(phase="key-backup")
    backup_key(db, V2_ROOT + "/keys")
    report(phase="checking-folders")
    if not list(roots()):
        if WSL:
            raise RuntimeError(f"未能读取 QQ 或微信附件目录。请确认本机存在附件，或在 {STATE / 'windows.json'} 中修改数据目录。")
        raise RuntimeError("未能读取 QQ 或微信附件目录。请在 macOS 的其他应用数据访问提示中允许 Chat Media Vault，并确认本机存在附件。")
    # Finish packs left by an interrupted run before scanning, so none of their files is packed twice.
    leftovers = Pipeline(remote, retention_days=days)
    try:
        for item in queued():
            leftovers.submit(item)
        leftovers.close()
    except BaseException:
        leftovers.abort()
        raise
    # A counting pass gives the dashboard totals and an ETA; the second pass keeps memory to one batch.
    report(phase="scanning")
    totals = dict(files=0, bytes=0, pending_files=0, pending_bytes=0)
    # Finish any device-number corrections before the upload thread opens its own database.
    with db:
        for rel, sig in candidates():
            totals["files"] += 1
            totals["bytes"] += sig[2]
            if not archived_after_remount(db, rel, sig):
                totals["pending_files"] += 1
                totals["pending_bytes"] += sig[2]
    # A pack resumed before the scan is already excluded from pending; record the baseline.
    run = load_status().get("run") or {}
    report(scan=dict(totals, at=time.time(), run_files=run.get("files", 0), run_bytes=run.get("bytes", 0)))
    pipeline = Pipeline(remote, retention_days=days)
    try:
        deferred = 0
        sequencer = Sequencer(db, device)
        batcher = vf.Batcher(BATCH, LIMIT)

        def flush(group, rows):
            item, locked = pack_v2(group, rows, sequencer, device)
            if item is not None:
                pipeline.submit(item)
            return locked

        for rel, sig in candidates():
            pipeline.check()
            if archived(db, rel, sig, "v2_files"):
                continue
            # A large single attachment gets its own pack if two copies fit on disk,
            # beside the read-back copies that packs still in flight will download.
            if not pipeline.room_for(2.2 * (max(BATCH, sig[2]) + MIB) + 512 * MIB):
                deferred += 1
                continue
            for group, rows in batcher.add(rel, sig):
                deferred += flush(group, rows)
        for group, rows in batcher.drain():
            deferred += flush(group, rows)
        pipeline.close()
    except BaseException:
        pipeline.abort()
        raise
    if days is not None:
        report(phase="pruning")
        prune_v2(db, days)
    if deferred:
        run = load_status().get("run") or {}
        report(run=dict(run, deferred=deferred))
        raise RuntimeError(f"{deferred} 个附件因临时空间不足或文件被占用，等待重试")
    with db:
        db.execute("INSERT OR REPLACE INTO meta VALUES('completed_v2',?)", (str(time.time()),))
    report(state="idle", phase="done", current=None)


def clean_workspace():
    # The first readdir on removable storage can be interrupted by macOS.
    # Retry only the listing, never replay a deletion or an upload.
    work = workspace()
    for tmp in interrupted_retry(lambda: list(work.iterdir())):
        if tmp.name.startswith(("build-", "verify-", "done-")) and not tmp.is_symlink():
            shutil.rmtree(tmp)


def consume_access_retry():
    """Accept only a recent, one-shot request. An old kickstart must not unpause a later check."""
    request = STATE / status.ACCESS_RETRY
    try:
        requested = request.stat().st_mtime
        request.unlink()
    except FileNotFoundError:
        return False
    return 0 <= time.time() - requested <= 60


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["init", "scan", "run", "scheduled", "backup-key", "show-passphrase",
                                           "status", "reindex"])
    action = parser.parse_args().action
    os.umask(0o077)
    if action == "status":
        print(json.dumps(status.build(STATE), ensure_ascii=False, indent=2))
        return
    if action == "scan":
        n = size = 0
        for _, sig in candidates():
            n += 1
            size += sig[2]
        print(f"{n} 个候选附件，{size / 1e9:.2f} GB")
        return
    STATE.mkdir(exist_ok=True, parents=True, mode=0o700)
    if action == "show-passphrase":
        config = json.loads((STATE / "config.json").read_text())
        print(recovery.show_password(STATE, config["archive_id"]).decode())
        return
    if action == "backup-key":
        with contextlib.closing(connect()) as db:
            db.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT)")
            prepare_v2(db, device_id())
            backup_key(db, V2_ROOT + "/keys")
        return
    with (STATE / "lock").open("a") as lock:
        # The dashboard probes this lock for an instant; a brief retry keeps that from skipping a run.
        for attempt in range(5):
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if attempt == 4:
                    print("已有归档任务正在运行")
                    return
                time.sleep(0.2)
        if action == "init":
            (STATE / "gnupg").mkdir(exist_ok=True, mode=0o700)
            if not (STATE / "config.json").exists():
                if not (STATE / "recovery.key").exists():
                    with (STATE / "recovery.key").open("x") as key:
                        key.write(secrets.token_urlsafe(48) + "\n")
                with (STATE / "config.json").open("x") as cfg:
                    json.dump({"archive_id": uuid.uuid4().hex[:16],
                               "local_retention_days": None}, cfg, indent=2)
            return
        scheduled = action == "scheduled" and sys.platform == "darwin" and not WSL
        paused = scheduled and (STATE / status.ACCESS_PAUSE).exists()
        if paused and not consume_access_retry():
            return
        token = _mac_scheduled.set(scheduled)
        try:
            if not (STATE / "recovery.key").is_file():
                raise RuntimeError("请从备份恢复 recovery.key")
            clean_workspace()
            with contextlib.closing(connect()) as db:
                db.execute("CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY,sig TEXT,sha TEXT,pack TEXT,digest TEXT)")
                db.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT)")
                ensure_pack_table(db)
                if action == "reindex":
                    packs, files = reindex_v2(db)
                    print(f"已从网盘清单补回 {packs} 个包、{files} 个本机附件的索引", flush=True)
                    return
                rotate(db, action == "run")
            if paused:
                (STATE / status.ACCESS_PAUSE).unlink(missing_ok=True)
        except BaseException as exc:
            if scheduled and isinstance(exc, storage.Unavailable) and isinstance(
                    exc.__cause__, (PermissionError, InterruptedError, TimeoutError)):
                (STATE / status.ACCESS_PAUSE).touch(mode=0o600)
            report(state="failed", current=None, activities={},
                   error=dict(at=time.time(), message=str(exc) or type(exc).__name__))
            raise
        finally:
            _mac_scheduled.reset(token)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        # A requested stop; unfinished packs stay queued for the next run.
        print(f"{datetime.datetime.now():%F %T} 任务已按请求停止，未完成的包将在下次运行时继续", file=sys.stderr)
        sys.exit(130)
    except Exception as exc:
        print(f"{datetime.datetime.now():%F %T} {exc}", file=sys.stderr)
        sys.exit(1)
