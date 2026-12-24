"""Keep the launcher, locks and keys local. Bind a migrated workspace to one volume."""
import functools
import json
from pathlib import Path
import plistlib
import subprocess


class Unavailable(RuntimeError):
    pass


@functools.lru_cache(maxsize=8)
def volume_uuid(mount, device):
    # Key the result by device too: a different volume can reuse the same name.
    data = subprocess.check_output(["/usr/sbin/diskutil", "info", "-plist", str(mount)], timeout=10)
    return plistlib.loads(data)["VolumeUUID"]


def layout(state):
    try:
        raw = (state / "storage.json").read_text()
    except FileNotFoundError:
        return state, {}
    try:
        spec = json.loads(raw)
        volume = Path(spec["volume"])
        if not volume.is_absolute() or not volume.is_mount() or volume.resolve() != volume:
            raise ValueError
        device = volume.stat().st_dev
        if volume_uuid(volume, device) != spec["uuid"]:
            raise ValueError

        def checked(relative):
            path = volume / relative
            if (not path.is_relative_to(volume) or path == volume or path.resolve() != path
                    or not path.is_dir() or path.stat().st_dev != device):
                raise ValueError
            return path

        work = checked(spec["workspace"])
        index = work / "index.sqlite"
        if not index.is_file() or index.is_symlink() or (work / "queue").is_symlink():
            raise ValueError
        sources = {}
        for app, relative in spec.get("sources", {}).items():
            if app not in ("com.tencent.qq", "com.tencent.xinWeChat"):
                raise ValueError
            base = checked(relative)
            checked(base / app)
            sources[app] = base
        return work, sources
    except (KeyError, AttributeError, ValueError, TypeError, OSError, RuntimeError,
            subprocess.SubprocessError, plistlib.InvalidFileException) as exc:
        raise Unavailable("请重新挂载原归档盘，检查工作目录、索引和附件目录后重试。") from exc
