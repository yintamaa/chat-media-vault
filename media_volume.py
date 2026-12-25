"""Manually mount or eject already provisioned macOS attachment images."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys

import storage

STATE = Path.home() / "Library/Application Support/ChatMediaArchive"


def hdiutil(*args):
    return subprocess.check_output(["/usr/bin/hdiutil", *args], timeout=90, stderr=subprocess.PIPE)


def check_backing(image, target):
    info = plistlib.loads(hdiutil("info", "-plist"))
    matches = [entry for entry in info["images"] if entry.get("image-path") == str(image)]
    if len(matches) != 1 or not any(entity.get("mount-point") == str(target)
                                   for entity in matches[0]["system-entities"]):
        raise storage.Unavailable("挂载点与指定的聊天附件映像不匹配，已停止。")


def require_closed(app):
    name = storage.APPS[app]
    if subprocess.run(["/usr/bin/pgrep", "-x", name], stdout=subprocess.DEVNULL, timeout=5).returncode != 1:
        raise storage.Unavailable(f"请先正常退出 {name}，再卸载聊天附件盘。")


def operate(spec, action):
    if action not in ("mount", "eject", "status"):
        raise ValueError
    volume, _ = storage.disk(spec)
    jobs = []
    for app, source in spec.get("sources", {}).items():
        if not isinstance(source, dict):
            continue
        image, target = storage.image_paths(volume, app, source)
        if target.is_mount():
            storage.image_root(target, app, source)
            check_backing(image, target)
            if action == "eject":
                require_closed(app)
        elif action == "status":
            raise storage.Unavailable(f"{storage.APPS[app]} 的聊天附件盘尚未挂载。")
        elif any(target.iterdir()):
            raise storage.Unavailable("挂载点已有本机文件，已停止。请先核对两边的数据。")
        jobs.append((app, source, image, target))
    if not jobs:
        raise storage.Unavailable("当前没有配置聊天附件映像。")

    for app, source, image, target in jobs:
        if storage.disk(spec)[0] != volume or storage.image_paths(volume, app, source) != (image, target):
            raise storage.Unavailable("外置盘或附件目录发生变化，请重新检查。")
        if action == "mount" and not target.is_mount():
            if any(target.iterdir()):
                raise storage.Unavailable("挂载点已有本机文件，已停止。")
            result = plistlib.loads(hdiutil("attach", "-nobrowse", "-mountpoint", str(target),
                                            "-plist", str(image)))
            if not any(item.get("mount-point") == str(target) for item in result["system-entities"]):
                raise storage.Unavailable("未能挂到指定目录，请检查外置盘。")
            check_backing(image, target)
            try:
                storage.image_root(target, app, source)
            except (ValueError, OSError, storage.Unavailable):
                # Only detach the image attached by this call. Never force an eject.
                check_backing(image, target)
                hdiutil("detach", str(target))
                raise
        if action == "eject":
            if target.is_mount():
                storage.image_root(target, app, source)
                check_backing(image, target)
                require_closed(app)
                hdiutil("detach", str(target))
            if target.is_mount():
                raise storage.Unavailable("卸载未完成，请勿拔盘。")
            print(f"{storage.APPS[app]} 附件盘已卸载。")
        else:
            storage.image_root(target, app, source)
            check_backing(image, target)
            print(f"{storage.APPS[app]} 附件盘可用。")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("mount", "eject", "status"))
    args = parser.parse_args()
    if sys.platform != "darwin":
        sys.exit("此入口仅支持 macOS。")
    os.umask(0o077)
    try:
        with (STATE / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            operate(json.loads((STATE / "storage.json").read_text()), args.action)
    except BlockingIOError:
        sys.exit("归档程序正在工作，请等它结束再试。")
    except storage.Unavailable as exc:
        sys.exit(str(exc))
    except (KeyError, ValueError, AttributeError, TypeError, OSError, plistlib.InvalidFileException,
            subprocess.SubprocessError):
        sys.exit("操作未完成。请核对原外置盘、映像、挂载目录和系统访问提示，勿强行拔盘。")


if __name__ == "__main__":
    main()
