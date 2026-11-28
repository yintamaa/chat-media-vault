#!/usr/bin/python3
"""Save an independently passphrase-encrypted copy of the archive key to Baidu Netdisk."""
import contextlib
import datetime
import getpass
import hashlib
import json
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import uuid

import rotate


def backup(passphrase):
    key = rotate.STATE / "recovery.key"
    original = key.read_bytes()
    if not original.strip():
        raise ValueError("本机恢复密钥为空。")
    if not passphrase.strip() or any(c in passphrase for c in "\r\n\0"):
        raise ValueError("备份口令必须是非空的单行文本。")
    password = passphrase.encode("utf-8") + b"\n"
    if secrets.compare_digest(password.strip(), original.strip()):
        raise ValueError("请选用独立于附件恢复密钥的口令。")
    config = json.loads((rotate.STATE / "config.json").read_text())
    remote = "ChatMediaArchive-" + config["archive_id"]
    with contextlib.closing(sqlite3.connect(rotate.STATE / "index.sqlite")) as db:
        db.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT)")
        rotate.prepare_remote(db, remote)

    # Each successful backup remains independently usable, including after a password change.
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    name = f"recovery-key-{stamp}-{uuid.uuid4().hex[:12]}.gpg"
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        package = folder / name
        command = [str(rotate.GPG), "--no-options", "--homedir", str(rotate.STATE / "gnupg"),
                   "--batch", "--no-symkey-cache", "--pinentry-mode", "loopback",
                   "--passphrase-fd", "0"]
        subprocess.run(command + ["--cipher-algo", "AES256", "--output", str(package),
                                  "--symmetric", str(key)], input=password, check=True)
        digest = hashlib.sha256(package.read_bytes()).hexdigest()
        rotate.drive("upload", str(package), remote + "/" + name)
        verified = folder / "readback"
        verified.mkdir()
        copy = rotate.download(remote, name, verified, digest)
        restored = subprocess.run(command + ["--decrypt", str(copy)], input=password,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True)
        if not secrets.compare_digest(restored.stdout, original):
            raise RuntimeError("云端副本解密后与原密钥不一致。")
    return remote + "/" + name


def main():
    os.umask(0o077)
    if not sys.stdin.isatty():
        sys.exit("请从本机交互终端打开此程序。")
    print("将附件恢复密钥加密备份到百度网盘。换机时需要这条独立口令，建议用多个随机词组成，并单独保存。")
    password = getpass.getpass("输入新的密钥备份口令（输入时不可见）：")
    if password != getpass.getpass("再输入一次："):
        sys.exit("两次输入不一致。")
    remote_path = backup(password)
    print("已从网盘取回密钥副本，解密并核对成功。\n我的应用数据/bdpan/" + remote_path)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as exc:
        sys.exit(f"密钥备份未通过验证：{exc}")
