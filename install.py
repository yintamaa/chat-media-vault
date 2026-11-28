#!/usr/bin/env python3
"""Install Chat Media Vault for the current macOS user."""
import hashlib
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile

from rotate import BDPAN, GPG, STATE

DEFAULT_LABEL = "io.github.yintamaa.chat-media-vault"


def existing_service(agents, script):
    for path in agents.glob("*.plist"):
        try:
            with path.open("rb") as src:
                spec = plistlib.load(src)
        except (OSError, ValueError, plistlib.InvalidFileException):
            continue
        if (str(script) in spec.get("ProgramArguments", []) or
                spec.get("AssociatedBundleIdentifiers") == [DEFAULT_LABEL]) and spec.get("Label") == path.stem:
            return path.stem
    return DEFAULT_LABEL


def write_file(path, content, mode):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        temp = Path(out.name)
        try:
            out.write(content)
            out.flush()
            os.fchmod(out.fileno(), mode)
            temp.replace(path)
        finally:
            if temp.exists():
                temp.unlink()


def install_worker(source):
    app = STATE / "Chat Media Vault.app"
    executable = app / "Contents/MacOS/ChatMediaVault"
    info = plistlib.dumps(dict(CFBundleIdentifier=DEFAULT_LABEL, CFBundleExecutable=executable.name,
                               CFBundleName="Chat Media Vault", CFBundlePackageType="APPL",
                               CFBundleVersion="1", LSUIElement=True,
                               NSAppDataUsageDescription="定时备份 QQ 和微信的旧附件到你的百度网盘。"))
    version = hashlib.sha256((source / "worker.m").read_bytes() + info).hexdigest()
    receipt = STATE / "worker-build"
    if executable.is_file() and receipt.is_file() and receipt.read_text() == version:
        return executable
    with tempfile.TemporaryDirectory(dir=STATE) as tmp:
        staged = Path(tmp) / app.name
        binary = staged / "Contents/MacOS" / executable.name
        binary.parent.mkdir(parents=True)
        subprocess.run(["/usr/bin/clang", "-framework", "Foundation", "-fobjc-arc",
                        source / "worker.m", "-o", binary], check=True)
        (staged / "Contents/Info.plist").write_bytes(info)
        subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", staged], check=True)
        if app.exists():
            app.rename(Path(tmp) / "previous.app")
        staged.rename(app)
    write_file(receipt, version.encode(), 0o600)
    return executable


def install():
    if sys.platform != "darwin":
        sys.exit("需要 macOS。")
    for executable in (BDPAN, GPG):
        if not shutil.which(str(executable)):
            sys.exit(f"找不到 {executable}，请先按 README 安装依赖。")
    os.umask(0o077)
    source = Path(__file__).resolve().parent
    agents = Path.home() / "Library/LaunchAgents"
    agents.mkdir(parents=True, exist_ok=True)
    STATE.mkdir(parents=True, exist_ok=True)
    script = STATE / "rotate.py"
    label = existing_service(agents, script)
    plist = agents / (label + ".plist")
    if plist.exists():
        with plist.open("rb") as src:
            old = plistlib.load(src)
            if str(script) not in old.get("ProgramArguments", []) and old.get("AssociatedBundleIdentifiers") != [DEFAULT_LABEL]:
                sys.exit(f"同名服务指向其他程序，请检查 {plist}")
    for name in ("recovery.py", "rotate.py", "restore.py", "restore.command", "authorize.command", "backup-key.command"):
        write_file(STATE / name, (source / name).read_bytes(), 0o700)
    subprocess.run(["/usr/bin/python3", "-B", script, "init"], check=True)
    write_file(STATE / "service-label", (label + "\n").encode(), 0o600)
    executable = install_worker(source)
    spec = dict(Label=label, ProgramArguments=[str(executable)], AssociatedBundleIdentifiers=[DEFAULT_LABEL],
                StartInterval=3600, RunAtLoad=True, ProcessType="Background", LowPriorityIO=True,
                Nice=10, StandardOutPath=str(STATE / "run.log"), StandardErrorPath=str(STATE / "error.log"),
                Umask=0o077)
    domain = f"gui/{os.getuid()}"
    service = f"{domain}/{label}"
    loaded = subprocess.run(["launchctl", "print", service], capture_output=True)
    if not plist.exists() or plistlib.loads(plist.read_bytes()) != spec:
        if not loaded.returncode:
            subprocess.run(["launchctl", "bootout", service], check=True)
        write_file(plist, plistlib.dumps(spec), 0o600)
        subprocess.run(["launchctl", "bootstrap", domain, plist], check=True)
    elif loaded.returncode:
        subprocess.run(["launchctl", "bootstrap", domain, plist], check=True)
    print(f"安装完成。授权入口位于 {STATE / 'authorize.command'}")


if __name__ == "__main__":
    install()
