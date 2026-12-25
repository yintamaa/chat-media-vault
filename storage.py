"""Keep the launcher, locks and keys local. Bind a migrated workspace to one volume."""
import ctypes
import functools
import json
import os
from pathlib import Path
import plistlib
import struct
import subprocess
import uuid


class Unavailable(RuntimeError):
    pass


@functools.lru_cache(maxsize=1)
def _getattrlist():
    # Cache the system call binding only. macOS can reuse a disk number on remount.
    call = ctypes.CDLL(None, use_errno=True).getattrlist
    call.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_ulong]
    call.restype = ctypes.c_int
    return call


def volume_uuid(mount):
    # <sys/attr.h>: ATTR_BIT_MAP_COUNT, ATTR_VOL_INFO | ATTR_VOL_UUID, FSOPT_NOFOLLOW_ANY.
    # Fetch the current volume UUID without starting diskutil per file.
    attrs = struct.pack("=HHIIIII", 5, 0, 0, 0x80040000, 0, 0, 0)
    result = ctypes.create_string_buffer(20)
    try:
        call = _getattrlist()
    except AttributeError:
        call = None
    if call and call(os.fsencode(mount), attrs, result, len(result), 0x800) == 0:
        length, value = struct.unpack("=I16s", result.raw)
        if length == len(result) and any(value):
            return str(uuid.UUID(bytes=value)).upper()
    data = subprocess.check_output(["/usr/sbin/diskutil", "info", "-plist", str(mount)], timeout=10)
    return plistlib.loads(data)["VolumeUUID"]


APPS = {"com.tencent.qq": "QQ", "com.tencent.xinWeChat": "WeChat"}


def checked(root, relative):
    path = root / relative
    if (not path.is_relative_to(root) or path == root or path.resolve() != path
            or not path.is_dir() or path.stat().st_dev != root.stat().st_dev):
        raise ValueError
    return path


def disk(spec):
    volume = Path(spec["volume"])
    if not volume.is_absolute() or not volume.is_mount() or volume.resolve() != volume:
        raise ValueError
    if volume_uuid(volume) != spec["uuid"]:
        raise ValueError
    work = checked(volume, spec["workspace"])
    index = work / "index.sqlite"
    if not index.is_file() or index.is_symlink() or (work / "queue").is_symlink():
        raise ValueError
    return volume, work


def image_paths(volume, app, source):
    """Never accept a caller-supplied mount point or a different app's container."""
    if app not in APPS or set(source) != {"image", "uuid"} or not source["uuid"]:
        raise ValueError
    image = checked(volume, source["image"])
    target = Path.home() / "Library/Containers" / app / "Data/Documents/.ChatMediaVolume"
    if image.suffix != ".sparsebundle" or target.resolve() != target or not target.is_dir():
        raise ValueError
    return image, target


def image_root(target, app, source):
    if not target.is_mount() or volume_uuid(target) != source["uuid"]:
        raise Unavailable(f"请先挂载 {APPS[app]} 的原聊天附件盘，再重试。")
    base = checked(target, "History")
    checked(target, base / app)
    return base


def layout(state):
    try:
        raw = (state / "storage.json").read_text()
    except FileNotFoundError:
        return state, {}
    try:
        spec = json.loads(raw)
        volume, work = disk(spec)
        sources = {}
        for app, source in spec.get("sources", {}).items():
            if app not in APPS:
                raise ValueError
            if isinstance(source, dict):
                _, target = image_paths(volume, app, source)
                sources[app] = image_root(target, app, source)
            else:
                base = checked(volume, source)
                checked(volume, base / app)
                sources[app] = base
        return work, sources
    except Unavailable:
        raise
    except (KeyError, AttributeError, ValueError, TypeError, OSError, RuntimeError,
            subprocess.SubprocessError, plistlib.InvalidFileException) as exc:
        raise Unavailable("请重新挂载原归档盘，检查工作目录、索引和附件目录后重试。") from exc
