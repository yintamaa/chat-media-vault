#!/usr/bin/env python3
"""Install Chat Media Vault for the current macOS user, or for Windows inside WSL."""
import hashlib
import json
import os
from pathlib import Path
import plistlib
import pwd
import shutil
import subprocess
import sys
import tempfile

from rotate import BDPAN, GPG, STATE, WSL

DEFAULT_LABEL = "io.github.yintamaa.chat-media-vault"
SCRIPTS = ("storage.py", "recovery.py", "rotate.py", "restore.py", "status.py", "vaultformat.py", "dashboard.py", "dashboard.html",
           "restore.command", "authorize.command", "backup-key.command", "dashboard.command")
RUNNER = """#!/bin/sh
cd "$(dirname "$0")" || exit 1
exec /usr/bin/python3 -B rotate.py scheduled >>run.log 2>>error.log
"""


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


def windows_path(expression):
    script = "[Console]::OutputEncoding=[Text.Encoding]::UTF8;" + expression
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                            capture_output=True, check=True, timeout=60)
    path = result.stdout.decode("utf-8").strip()
    if not path:
        raise RuntimeError(f"未能读取 Windows 目录：{expression}")
    converted = subprocess.run(["wslpath", "-u", path], capture_output=True, check=True, text=True)
    return converted.stdout.strip()


def task_command(distro, user, runner):
    if not distro or any(c.isspace() or c == '"' for c in distro + user + str(runner)):
        sys.exit("WSL 发行版名称、用户名和用户目录中不能包含空格或引号。")
    # conhost --headless keeps the hourly task from flashing a console window.
    # -u pins the installing user; the distribution's default user may own a different vault.
    return f"conhost.exe --headless wsl.exe -d {distro} -u {user} --exec {runner}"


def install_windows(source):
    for executable in ("powershell.exe", "schtasks.exe", "wslpath"):
        if not shutil.which(executable):
            sys.exit(f"找不到 {executable}，请确认在 WSL 中运行并已启用 Windows 互操作。")
    folders = STATE / "windows.json"
    if not folders.exists():
        documents = windows_path("[Environment]::GetFolderPath('MyDocuments')")
        downloads = windows_path("(New-Object -ComObject Shell.Application).NameSpace('shell:Downloads').Self.Path")
        write_file(folders, json.dumps(dict(wechat=documents, qq=documents, downloads=downloads),
                                       ensure_ascii=False, indent=2).encode(), 0o600)
    for name in SCRIPTS:
        write_file(STATE / name, (source / name).read_bytes(), 0o700)
    runner = STATE / "run-scheduled.sh"
    write_file(runner, RUNNER.encode(), 0o700)
    subprocess.run(["/usr/bin/python3", "-B", STATE / "rotate.py", "init"], check=True)
    command = task_command(os.environ.get("WSL_DISTRO_NAME", ""), pwd.getpwuid(os.getuid()).pw_name, runner)
    # One task per vault, so installs from several distributions do not replace each other.
    task = "ChatMediaVault-" + json.loads((STATE / "config.json").read_text())["archive_id"]
    subprocess.run(["schtasks.exe", "/Create", "/F", "/SC", "HOURLY", "/TN", task, "/TR", command],
                   check=True, stdout=subprocess.DEVNULL)
    write_file(STATE / "service-label", (task + "\n").encode(), 0o600)
    print(f"已注册 Windows 计划任务 {task}。")
    print(f"安装完成。在 WSL 中运行 {STATE / 'authorize.command'} 完成百度网盘授权。")
    print(f"微信、QQ 数据目录记录在 {folders}，如已更改存储位置请修改后重新运行归档。")


def install():
    if sys.platform != "darwin" and not WSL:
        sys.exit("需要 macOS，或 Windows 上的 WSL。")
    for executable in (BDPAN, GPG):
        if not shutil.which(str(executable)):
            sys.exit(f"找不到 {executable}，请先按 README 安装依赖。")
    os.umask(0o077)
    source = Path(__file__).resolve().parent
    if WSL:
        STATE.mkdir(parents=True, exist_ok=True)
        return install_windows(source)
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
    for name in (*SCRIPTS, "media_volume.py"):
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
