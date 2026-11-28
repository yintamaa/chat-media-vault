"""Imported first by every test module: point the worker at a throwaway state directory.

Tests patch STATE per case, but any call made outside such a patch must never reach the
real installation, where a live worker may be running.
"""
import atexit
from pathlib import Path
import shutil
import tempfile

import rotate

_root = Path(tempfile.mkdtemp(prefix="cmv-test-state-"))
atexit.register(shutil.rmtree, _root, True)
rotate.STATE = _root
rotate.windows_folders.cache_clear()
rotate.RETRY_DELAYS = (0, 0)
