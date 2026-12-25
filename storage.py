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
        if volume_uuid(volume) != spec["uuid"]:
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
