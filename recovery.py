"""Keep a verified encrypted cloud copy of a vault key without interactive prompts."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile

SERVICE = "io.github.yintamaa.chat-media-vault.recovery"


def keychain_password(archive_id):
    if not re.fullmatch(r"[0-9a-f]{16}", archive_id):
        raise ValueError("archive_id 格式错误")
    read = ["/usr/bin/security", "find-generic-password", "-s", SERVICE, "-a", archive_id, "-w"]
    result = subprocess.run(read, capture_output=True, timeout=30)
    if result.returncode == 44:  # errSecItemNotFound
        password = secrets.token_hex(32).encode()
        # security's stdin command interface keeps the secret out of argv and shell history.
        command = f"add-generic-password -s {SERVICE} -a {archive_id} -w ".encode() + password + b"\n"
        subprocess.run(["/usr/bin/security", "-i"], input=command, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=30, check=True)
        result = subprocess.run(read, capture_output=True, timeout=30)
        if result.returncode or not secrets.compare_digest(result.stdout.rstrip(b"\n"), password):
            raise RuntimeError("新建的钥匙串口令未能读回验证")
    if result.returncode:
        raise RuntimeError(f"登录钥匙串读取失败，退出码 {result.returncode}")
    value = result.stdout.rstrip(b"\n")
    if not re.fullmatch(b"[0-9a-f]{64}", value):
        raise RuntimeError("钥匙串项目格式异常")
    return value


def verify_or_upload(state, remote, gpg, drive, download):
    archive_id = json.loads((state / "config.json").read_text())["archive_id"]
    with (state / "key-backup.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        password = keychain_password(archive_id)
        key = state / "recovery.key"
        original = key.read_bytes()
        if not original.strip():
            raise ValueError("恢复密钥为空")
        # Both inputs have high entropy. A changed key or wrapping password gets a new cloud file.
        version = hashlib.sha256(archive_id.encode() + password + original).hexdigest()[:32]
        name = f"recovery-key-auto-{version}.gpg"
        package = state / name
        cmd = [str(gpg), "--no-options", "--homedir", str(state / "gnupg"), "--batch",
               "--no-symkey-cache", "--pinentry-mode", "loopback", "--passphrase-fd", "0"]
        with tempfile.TemporaryDirectory(dir=state, prefix="key-work-") as tmp:
            folder = Path(tmp)
            if not package.exists():
                staged = folder / name
                subprocess.run(cmd + ["--cipher-algo", "AES256", "--output", str(staged),
                                      "--symmetric", str(key)], input=password + b"\n", check=True)
                os.replace(staged, package)
            digest = hashlib.sha256(package.read_bytes()).hexdigest()
            # bdpan reuses identical uploads; retaining the ciphertext also makes retries idempotent.
            drive("upload", str(package), remote + "/" + name)
            verified = download(remote, name, folder, digest)
            restored = subprocess.run(cmd + ["--decrypt", str(verified)], input=password + b"\n",
                                      stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True)
            if not secrets.compare_digest(restored.stdout, original):
                raise RuntimeError("云端密钥副本未通过解密校验")
        return remote + "/" + name
