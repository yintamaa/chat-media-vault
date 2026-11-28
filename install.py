#!/usr/bin/env python3
"""Install Chat Media Vault for the current macOS user."""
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
        if str(script) in spec.get("ProgramArguments", []) and spec.get("Label") == path.stem:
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
            if str(script) not in plistlib.load(src).get("ProgramArguments", []):
                sys.exit(f"同名服务指向其他程序，请检查 {plist}")
    for name in ("rotate.py", "authorize.command", "backup-key.command"):
        write_file(STATE / name, (source / name).read_bytes(), 0o700)
    subprocess.run(["/usr/bin/python3", "-B", script, "init"], check=True)
    write_file(STATE / "service-label", (label + "\n").encode(), 0o600)
    if not plist.exists():
        spec = dict(Label=label, ProgramArguments=["/usr/bin/python3", "-B", str(script), "scheduled"],
                    StartInterval=3600, RunAtLoad=True, ProcessType="Background", LowPriorityIO=True,
                    Nice=10, StandardOutPath=str(STATE / "run.log"), StandardErrorPath=str(STATE / "error.log"),
                    Umask=0o077)
        write_file(plist, plistlib.dumps(spec), 0o600)
    domain = f"gui/{os.getuid()}"
    loaded = subprocess.run(["launchctl", "print", f"{domain}/{label}"], capture_output=True)
    if loaded.returncode:
        subprocess.run(["launchctl", "bootstrap", domain, plist], check=True)
    print(f"安装完成。授权入口位于 {STATE / 'authorize.command'}")


if __name__ == "__main__":
    install()
