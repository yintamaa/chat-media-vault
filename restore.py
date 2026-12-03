#!/usr/bin/env python3
"""Restore archived QQ and WeChat attachments to their original relative paths."""
import argparse
import contextlib
import json
from decimal import Decimal
import errno
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import zlib

import rotate
import vaultformat as vf


VAULT_NAME = re.compile(r"ChatMediaArchive-[0-9a-f]{16}")
# Format v2 keeps one archive per Baidu account, shared by every device, under a fixed name.
V2_ROOT = "ChatMediaArchive"
KEY_PAIR = re.compile(r"recovery-key-auto-([0-9a-f]{32})")
OUTCOMES = ("restored", "identical", "conflicts")


def remote_files(folder):
    return rotate.list_remote(folder)


def fetch(remote, name, folder):
    for attempt in range(3):
        with tempfile.TemporaryDirectory(dir=folder) as tmp:
            try:
                rotate.transfer("download", remote + "/" + name, tmp)
            except (RuntimeError, subprocess.TimeoutExpired):
                if attempt == 2:
                    raise
                time.sleep(2 ** attempt)
                continue
            downloaded = Path(tmp) / name
            if not downloaded.is_file() or downloaded.is_symlink():
                raise ValueError("网盘下载未生成预期文件")
            return downloaded.replace(folder / name)


def decrypt(source, dest, passfile, gpg_home):
    subprocess.run([rotate.GPG, "--no-options", "--homedir", gpg_home, "--batch",
                    "--no-symkey-cache", "--pinentry-mode", "loopback", "--passphrase-file", passfile,
                    "--output", dest, "--decrypt", source], check=True, stderr=subprocess.DEVNULL)


def parts_for(member, patterns):
    if not member.isfile():
        raise ValueError("归档包含不安全的路径或文件类型")
    return safe_parts(member.name, patterns)


def safe_parts(name, patterns):
    parts = tuple(name.split("/"))
    if any(part in ("", ".", "..") or "\0" in part for part in parts):
        raise ValueError("归档包含不安全的路径或文件类型")
    for pattern in patterns:
        prefix = pattern.split("/")
        if len(parts) > len(prefix) and all(a == "*" or a == b for a, b in zip(prefix, parts)):
            return parts
    raise ValueError("归档成员位于支持的附件目录之外")


@contextlib.contextmanager
def parent_directory(root, parts):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, flags)
    try:
        for part in parts:
            try:
                child = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def restore_file(parent, name, member, contents):
    temp = ".cmv-restore-" + secrets.token_hex(12)
    fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=parent)
    try:
        with os.fdopen(fd, "wb") as out:
            reader = rotate.HashReader(contents)
            shutil.copyfileobj(reader, out, 1024 * 1024)
            out.flush()
            if out.tell() != member.size:
                raise ValueError("归档成员长度不符")
            mtime = int(Decimal(member.pax_headers.get("mtime", str(member.mtime))) * 10**9)
            os.utime(out.fileno(), ns=(mtime, mtime))
            os.fchmod(out.fileno(), member.mode & 0o777)
        try:
            os.link(temp, name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
            return "restored"
        except FileExistsError:
            st = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if not stat.S_ISREG(st.st_mode) or st.st_size != member.size:
                return "conflicts"
            with os.fdopen(os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent), "rb") as existing:
                return "identical" if rotate.copy_hash(existing) == reader.digest.hexdigest() else "conflicts"
    finally:
        os.unlink(temp, dir_fd=parent)


def place(member, parts, contents, destination):
    """Write one archive member at parts, under destination or the app's own folder when it is None."""
    try:
        if destination is None:
            root = rotate.source_root(parts[0])
            # A replacement computer may not have the app folder yet.
            root.mkdir(parents=True, exist_ok=True)
        else:
            root = destination
        with parent_directory(root, parts[:-1]) as parent:
            outcome = restore_file(parent, parts[-1], member, contents)
    except OSError as exc:
        if exc.errno not in (errno.ELOOP, errno.ENOTDIR):
            raise
        outcome = "conflicts"
    if outcome == "conflicts":
        print(f"保留现有路径：{'/'.join(parts)}", file=sys.stderr)
    return outcome


def extract(package, destination, seen, patterns=rotate.ALL_PATTERNS):
    """Restore under destination, or under each app's own folder when destination is None."""
    counts = dict.fromkeys(OUTCOMES, 0)
    with tarfile.open(package, mode="r:gz") as tar:
        members = [(member, parts_for(member, patterns)) for member in tar.getmembers()]
        names = {m.name for m, _ in members}
        if len(names) != len(members):
            raise ValueError("归档中存在重复路径")
        for member, parts in members:
            if member.name in seen:
                continue
            with tar.extractfile(member) as contents:
                counts[place(member, parts, contents, destination)] += 1
            seen.add(member.name)
    return counts


def current_platform():
    return "win" if rotate.WSL else "mac"


def folders(path):
    return sorted(r["server_filename"] for r in remote_files(path) if r["isdir"])


def v2_masters(root, keyfile, key_version, work, home):
    """Master keys to try on manifests: the given recovery.key, then every escrowed key in keys/.

    Each device seals its manifests with its own recovery.key, so a shared archive can need several.
    """
    masters = [keyfile] if keyfile is not None else []
    try:
        names = {r["server_filename"] for r in remote_files(root + "/keys") if not r["isdir"]}
    except RuntimeError:
        names = set()
    for name in sorted(names):
        match = KEY_PAIR.fullmatch(name[:-len(".passphrase")]) if name.endswith(".passphrase") else None
        if not match or name[:-len(".passphrase")] + ".gpg" not in names:
            continue
        if key_version and match.group(1) != key_version:
            continue
        stem = match.group(0)
        wrap = fetch(root + "/keys", stem + ".passphrase", work)
        encrypted = fetch(root + "/keys", stem + ".gpg", work)
        key = work / (stem + ".key")
        decrypt(encrypted, key, wrap, home)
        masters.append(key)
    if not masters:
        raise ValueError("keys/ 中没有托管的密钥。请用 --key 指定恢复密钥。")
    return masters


def v2_packs(root, product, account, month):
    """Yield (cloud folder, pack stem) for each pack whose folder matches the filters."""
    for p in folders(root + "/data"):
        if product and p != product:
            continue
        for a in folders(f"{root}/data/{p}"):
            if account and a != account:
                continue
            for m in folders(f"{root}/data/{p}/{a}"):
                if month and not m.startswith(month):
                    continue
                folder = f"{root}/data/{p}/{a}/{m}"
                names = {r["server_filename"] for r in remote_files(folder) if not r["isdir"]}
                for name in sorted(names):
                    stem = name[:-len(".manifest")]
                    if name.endswith(".manifest") and stem + ".pack" in names:
                        yield folder, stem


def open_manifest(path, masters, home):
    for master in masters:
        try:
            return vf.GPG(rotate.GPG, home, master).open_manifest(path)
        except (RuntimeError, ValueError):
            continue
    return None


def extract_v2(package, manifest, wanted, destination, patterns, gpg):
    """Restore the wanted members of a v2 pack after checking it against its manifest."""
    # The manifest is authenticated by the master key; a matching hash means the pack is exactly as sealed.
    if package.stat().st_size != manifest["pack_size"] or vf.file_hash(package) != manifest["pack_sha256"]:
        raise ValueError("包与清单记录的大小或哈希不符")
    listed = {f["path"] for f in manifest["files"]}
    counts = dict.fromkeys(OUTCOMES, 0)
    with gpg.decrypt_with_key(manifest["pack_key"], package) as proc:
        with proc.stdout, tarfile.open(fileobj=proc.stdout, mode="r|gz") as tar:
            for member in tar:
                if not member.isfile() or member.name not in listed:
                    raise ValueError("归档成员与清单不符")
                if member.name not in wanted:
                    continue
                rel = vf.local_rel(manifest["platform"], manifest["product"], manifest["account"], member.name)
                parts = safe_parts(rel, patterns)
                counts[place(member, parts, tar.extractfile(member), destination)] += 1
            while proc.stdout.read(vf.MIB):
                pass
    if proc.returncode:
        raise ValueError("解密失败")
    return counts


def already_there(manifest, entry, destination):
    """Whether the restore target already holds exactly this archived file."""
    rel = vf.local_rel(manifest["platform"], manifest["product"], manifest["account"], entry["path"])
    root = destination if destination is not None else rotate.source_root(rel.split("/", 1)[0])
    path = root / rel
    try:
        st = path.lstat()
        return stat.S_ISREG(st.st_mode) and st.st_size == entry["size"] and vf.file_hash(path) == entry["sha256"]
    except (FileNotFoundError, NotADirectoryError, PermissionError):
        return False


def restore_v2(root, pack, destination, keyfile=None, key_version=None, product=None, account=None,
               month=None, kind=None):
    """Restore a format v2 archive, optionally narrowed to a product, account folder, month prefix or kind.

    Newer packs win when the same attachment was archived more than once.
    """
    if month and not re.fullmatch(r"\d{4}(-(0[1-9]|1[0-2]))?|undated", month):
        raise ValueError("--month 应为 2025、2025-05 或 undated")
    if destination is None:
        patterns = rotate.PATTERNS
    else:
        patterns = rotate.ALL_PATTERNS
        destination.mkdir(parents=True, exist_ok=True)
    platform = current_platform()
    total = dict.fromkeys(OUTCOMES, 0)
    total.update(damaged=0, other_platform=0)
    damaged = []
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="cmv-") as tmp:
        work = Path(tmp)
        home = work / "g"
        home.mkdir(mode=0o700)
        if "FORMAT" not in {r["server_filename"] for r in remote_files(root) if not r["isdir"]}:
            raise ValueError(f"{root} 中没有 FORMAT 文件，不是 v2 归档")
        try:
            version = json.loads(fetch(root, "FORMAT", work).read_text()).get("format")
        except (ValueError, AttributeError):
            version = None
        if version != vf.FORMAT_VERSION:
            raise ValueError(f"{root} 的格式版本 {version} 不受此版本支持")
        masters = v2_masters(root, keyfile, key_version, work, home)
        entries = list(v2_packs(root, product, account, month))
        if pack:
            entries = [e for e in entries if e[1] + ".pack" == pack]
            if not entries:
                raise ValueError("指定的附件包不在此归档中，或不符合筛选条件")
        if not entries:
            raise ValueError("未找到符合条件的附件包")
        manifests = []
        for folder, stem in entries:
            path = fetch(folder, stem + ".manifest", work)
            manifest = open_manifest(path, masters, home)
            if manifest is None or manifest.get("pack") != stem + ".pack":
                damaged.append(stem + ".pack")
                print(f"{stem}.manifest 无法用现有密钥解开或与包名不符，已跳过", file=sys.stderr, flush=True)
                continue
            manifests.append((folder, manifest))
        manifests.sort(key=lambda fm: fm[1]["created_at"], reverse=True)
        seen = set()
        for folder, manifest in manifests:
            owner = (manifest["product"], manifest["account"])
            if destination is None and manifest["platform"] != platform:
                total["other_platform"] += len(manifest["files"])
                continue
            wanted = {f["path"] for f in manifest["files"]
                      if (not kind or f["kind"] == kind) and owner + (f["path"],) not in seen}
            # Files already in place need no download; a pack whose wanted files are all present is skipped.
            present = {f["path"] for f in manifest["files"]
                       if f["path"] in wanted and already_there(manifest, f, destination)}
            total["identical"] += len(present)
            seen.update(owner + (path,) for path in present)
            wanted -= present
            if not wanted:
                continue
            gpg = vf.GPG(rotate.GPG, home, masters[0])
            with tempfile.TemporaryDirectory(dir=work) as batch:
                package = fetch(folder, manifest["pack"], Path(batch))
                try:
                    counts = extract_v2(package, manifest, wanted, destination, patterns, gpg)
                except (tarfile.TarError, EOFError, zlib.error, ValueError) as exc:
                    damaged.append(manifest["pack"])
                    print(f"{manifest['pack']} 无法校验或解包，已跳过：{exc}", file=sys.stderr, flush=True)
                    continue
            seen.update(owner + (path,) for path in wanted)
            for k, v in counts.items():
                total[k] += v
            print(f"{manifest['pack']} 已恢复 {counts['restored']}，已有相同文件 {counts['identical']}，"
                  f"冲突 {counts['conflicts']}", flush=True)
    if damaged and len(damaged) == len(entries):
        raise ValueError("所有附件包都无法解开，请确认恢复密钥与归档对应")
    if damaged:
        print(f"{len(damaged)} 个附件包已损坏并跳过：{'、'.join(damaged)}", file=sys.stderr)
    if total["other_platform"]:
        print(f"{total['other_platform']} 个附件来自其他平台，恢复到原目录时已跳过；可用 --to 恢复到单独目录",
              file=sys.stderr)
    total["damaged"] = len(damaged)
    return total


def restore(vault, pack, destination, keyfile=None, key_version=None, **filters):
    """destination None restores into the current platform's original attachment folders."""
    if vault == V2_ROOT:
        return restore_v2(vault, pack, destination, keyfile, key_version, **filters)
    if any(filters.values()):
        raise ValueError("按产品、账号、月份或类型筛选仅适用于 v2 归档 ChatMediaArchive")
    if not VAULT_NAME.fullmatch(vault):
        raise ValueError("请输入网盘中的归档目录名：ChatMediaArchive，或 ChatMediaArchive- 加 16 位编号")
    files = {r["server_filename"]: r for r in remote_files(vault) if not r["isdir"]}
    packs = [n for n in files if re.fullmatch(r"chat-[0-9a-f]{32}\.tar\.gz\.gpg", n)]
    packs.sort(key=lambda n: (files[n].get("server_ctime", 0), n), reverse=True)
    if pack:
        if pack not in packs:
            raise ValueError("指定的附件包不在此归档目录中")
        packs = [pack]
    if not packs:
        raise ValueError("未找到附件包")
    if destination is None:
        # Original paths only accept this platform's layout; other layouts can go to --to.
        patterns = rotate.PATTERNS
    else:
        patterns = rotate.ALL_PATTERNS
        destination.mkdir(parents=True, exist_ok=True)
    seen = set()
    total = dict(restored=0, identical=0, conflicts=0)
    damaged = []
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="cmv-") as tmp:
        work = Path(tmp)
        home = work / "g"
        home.mkdir(mode=0o700)
        if keyfile is None:
            pairs = [n[:-len(".passphrase")] for n in files
                     if re.fullmatch(r"recovery-key-auto-[0-9a-f]{32}\.passphrase", n)
                     and n[:-len(".passphrase")] + ".gpg" in files]
            if key_version:
                pairs = [p for p in pairs if p == "recovery-key-auto-" + key_version]
            if len(pairs) != 1:
                raise ValueError("没有唯一的托管密钥对。可使用 --key 指定恢复密钥，或 --key-version 指定云端版本。")
            wrap = fetch(vault, pairs[0] + ".passphrase", work)
            encrypted_key = fetch(vault, pairs[0] + ".gpg", work)
            keyfile = work / "recovered.key"
            decrypt(encrypted_key, keyfile, wrap, home)
        for name in packs:
            with tempfile.TemporaryDirectory(dir=work) as batch:
                folder = Path(batch)
                encrypted = fetch(vault, name, folder)
                payload = folder / "payload.tar.gz"
                try:
                    decrypt(encrypted, payload, keyfile, home)
                    counts = extract(payload, destination, seen, patterns)
                except (subprocess.CalledProcessError, tarfile.TarError, EOFError, zlib.error, ValueError) as exc:
                    # A damaged pack, for example one superseded after a repair, must not stop the rest.
                    damaged.append(name)
                    print(f"{name} 无法解密或解包，已跳过：{exc}", file=sys.stderr, flush=True)
                    continue
                for k, v in counts.items():
                    total[k] += v
                print(f"{name} 已恢复 {counts['restored']}，已有相同文件 {counts['identical']}，冲突 {counts['conflicts']}", flush=True)
    if damaged and len(damaged) == len(packs):
        raise ValueError("所有附件包都无法解密或解包，请确认恢复密钥与归档目录对应")
    if damaged:
        print(f"{len(damaged)} 个附件包已损坏并跳过：{'、'.join(damaged)}", file=sys.stderr)
    total["damaged"] = len(damaged)
    return total


def interactive():
    vaults = sorted(row["server_filename"] for row in remote_files("/")
                    if row["isdir"] and (VAULT_NAME.fullmatch(row["server_filename"])
                                         or row["server_filename"] == V2_ROOT))
    if not vaults:
        raise ValueError("当前百度账号没有 Chat Media Vault 归档。请先确认授权账号。")
    for i, name in enumerate(vaults, 1):
        print(f"{i}. {name}" + ("（v2，按产品、账号、月份组织）" if name == V2_ROOT else ""))
    choice = input("输入要恢复的归档编号，直接回车取消：").strip()
    if not choice:
        return 0
    if not choice.isascii() or not choice.isdigit() or not 1 <= int(choice) <= len(vaults):
        raise ValueError("归档编号无效")
    vault = vaults[int(choice) - 1]
    print("1. 补回当前用户微信、QQ 原目录中的缺失附件（建议先退出这两个应用）")
    print("2. 在下载目录中新建文件夹，按原目录结构恢复")
    choice = input("输入 1 或 2，直接回车取消：").strip()
    if not choice:
        return 0
    if choice not in ("1", "2"):
        raise ValueError("目标编号无效")
    if choice == "1":
        destination = None
    else:
        downloads = rotate.windows_folders()["downloads"] if rotate.WSL else Path.home() / "Downloads"
        downloads.mkdir(exist_ok=True)
        destination = Path(tempfile.mkdtemp(prefix="chat-restored-", dir=downloads))
    key = None
    config = rotate.STATE / "config.json"
    localkey = rotate.STATE / "recovery.key"
    if config.exists() and localkey.is_file():
        # A v2 archive may hold this device's packs; its own key is tried before the escrowed ones.
        if vault in (V2_ROOT, "ChatMediaArchive-" + json.loads(config.read_text())["archive_id"]):
            key = localkey
    counts = restore(vault, None, destination, key)
    print(f"目标目录：{destination or '微信、QQ 原目录'}；已恢复 {counts['restored']}，已有相同文件 {counts['identical']}，"
          f"冲突 {counts['conflicts']}，损坏的包 {counts['damaged']}")
    return 2 if counts["conflicts"] or counts["damaged"] else 0


def main():
    os.umask(0o077)
    if len(sys.argv) == 1 and sys.stdin.isatty():
        return interactive()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vault", required=True, help="百度网盘中原归档目录的名称")
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument("--pack", help="单个附件包的完整文件名")
    selection.add_argument("--all", action="store_true", help="恢复归档目录中的所有附件包")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--original", action="store_true", help="恢复到当前用户的原始附件路径")
    target.add_argument("--to", type=Path, help="将原目录结构恢复到其他位置")
    keys = parser.add_mutually_exclusive_group()
    keys.add_argument("--key", type=Path, help="使用指定的本地 recovery.key")
    keys.add_argument("--key-version", help="选择指定的托管密钥版本")
    narrow = parser.add_argument_group("v2 归档筛选")
    narrow.add_argument("--product", choices=("qq", "wechat"), help="只恢复一种应用")
    narrow.add_argument("--account", help="只恢复一个账号，填写网盘中的账号目录名")
    narrow.add_argument("--month", help="只恢复某月（2025-05）或某年（2025），无日期的附件填 undated")
    narrow.add_argument("--kind", choices=("image", "video", "file", "voice", "sticker", "other"),
                        help="只恢复一种类型")
    args = parser.parse_args()
    counts = restore(args.vault, args.pack, args.to, args.key, args.key_version, product=args.product,
                     account=args.account, month=args.month, kind=args.kind)
    return 2 if counts["conflicts"] or counts["damaged"] else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, tarfile.TarError, subprocess.SubprocessError, RuntimeError) as exc:
        sys.exit(f"恢复未完成：{exc}")
