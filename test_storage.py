import ctypes
import io
import json
from pathlib import Path
import sqlite3
import struct
import tarfile
import tempfile
import unittest
import uuid
from unittest.mock import patch

import _testenv  # noqa: F401
import restore
import rotate
import status
import storage


class VolumeIdentity(unittest.TestCase):
    def test_same_mount_and_device_do_not_reuse_old_uuid(self):
        values = [uuid.uuid4(), uuid.uuid4()]
        remaining = iter(values)

        def read_uuid(path, attrs, result, size, options):
            ctypes.memmove(result, struct.pack("=I16s", 20, next(remaining).bytes), size)
            return 0

        with patch.object(storage, "_getattrlist", return_value=read_uuid):
            for value in values:
                self.assertEqual(storage.volume_uuid(Path("/Volumes/Test")), str(value).upper())


class ExternalStorage(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.state = self.root / "local"
        self.mount = self.root / "mounted"
        self.work = self.mount / "work"
        self.state.mkdir()
        self.work.mkdir(parents=True)
        self.spec = dict(volume=str(self.mount), uuid="test-volume", workspace="work")
        self.config = self.state / "storage.json"
        self.config.write_text(json.dumps(self.spec))
        with sqlite3.connect(self.work / "index.sqlite") as db:
            db.execute("CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT)")
        for item in [patch.object(rotate, "STATE", self.state), patch.object(rotate, "WSL", False),
                     patch.object(rotate, "PATTERNS", rotate.MAC_PATTERNS),
                     patch.object(rotate, "BASE", self.root / "containers"),
                     patch.object(Path, "is_mount", lambda p: p.is_dir() and p == self.mount),
                     patch.object(storage, "volume_uuid", return_value="test-volume")]:
            item.start()
            self.addCleanup(item.stop)

    def test_disconnect_wrong_disk_and_remount(self):
        self.assertEqual(rotate.queue_dir(), self.work / "queue")
        self.mount.rename(self.root / "offline")
        with self.assertRaises(storage.Unavailable):
            rotate.connect()
        self.assertEqual(status.build(self.state)["worker"]["state"], "failed")
        self.assertFalse(self.mount.exists())
        self.assertFalse((self.state / "index.sqlite").exists())
        (self.root / "offline").rename(self.mount)
        with patch.object(storage, "volume_uuid", return_value="another-device"):
            with self.assertRaises(storage.Unavailable):
                rotate.queue_dir()
        with rotate.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM meta").fetchone()[0], 0)
        (self.work / "index.sqlite").unlink()
        with self.assertRaises(storage.Unavailable):
            rotate.connect()
        self.assertFalse((self.work / "index.sqlite").exists())

    def test_source_and_restore_recheck_uuid_without_new_scan(self):
        bundle = "com.tencent.qq"
        (self.mount / "media" / bundle).mkdir(parents=True)
        self.spec["sources"] = {bundle: "media"}
        self.config.write_text(json.dumps(self.spec))
        self.assertEqual(rotate.source_root(bundle), self.mount / "media")
        with patch.object(storage, "volume_uuid", return_value="replacement"):
            with self.assertRaises(storage.Unavailable):
                rotate.locate(bundle + "/sample")
            with self.assertRaises(storage.Unavailable):
                restore.place(tarfile.TarInfo("sample"), (bundle, "sample"), io.BytesIO(), None)
        self.assertFalse((self.mount / "media" / bundle / "sample").exists())

    def test_interrupted_mount_listing_is_retried_without_touching_links(self):
        temporary = self.work / "build-fixture"
        temporary.mkdir()
        outside = self.state / "untouched"
        outside.mkdir()
        (self.work / "done-link").symlink_to(outside)
        with patch.object(Path, "iterdir", side_effect=[InterruptedError(), [temporary, self.work / "done-link"]]):
            rotate.clean_workspace()
        self.assertFalse(temporary.exists())
        self.assertTrue(outside.exists())
        with patch.object(Path, "iterdir", side_effect=PermissionError()):
            with self.assertRaises(PermissionError):
                rotate.clean_workspace()

    def test_reject_redirected_work_and_queue(self):
        (self.work / "queue").symlink_to(self.state)
        with self.assertRaises(storage.Unavailable):
            rotate.queue_dir()
        (self.work / "queue").unlink()
        self.work.rename(self.root / "outside")
        self.work.symlink_to(self.root / "outside")
        with self.assertRaises(storage.Unavailable):
            rotate.connect()

    def test_explicit_sources_keep_archive_names_and_restore_target(self):
        self.spec["sources"] = {}
        for pat in [rotate.MAC_PATTERNS[0], rotate.MAC_PATTERNS[-1]]:
            app = pat.split("/")[0]
            self.spec["sources"][app] = app + "-media"
            folder = self.mount / (app + "-media") / pat.replace("*", "fixture")
            folder.mkdir(parents=True)
        self.config.write_text(json.dumps(self.spec))
        roots = list(rotate.roots())
        self.assertEqual(len(roots), 2)
        for base, folder in roots:
            rel = (folder / "test.png").relative_to(base).as_posix()
            self.assertEqual(rotate.locate(rel), folder / "test.png")
            member = tarfile.TarInfo(rel)
            member.size = 3
            self.assertEqual(restore.place(member, rel.split("/"), io.BytesIO(b"123"), None), "restored")
            self.assertEqual((folder / "test.png").read_bytes(), b"123")
            (folder / "bad").symlink_to(self.state)
            with patch("sys.stderr", io.StringIO()):
                self.assertEqual(restore.place(member, (folder / "bad" / "test.png").relative_to(base).parts,
                                               io.BytesIO(b"123"), None), "conflicts")
            self.assertFalse((self.state / "test.png").exists())
        self.assertFalse(rotate.BASE.exists())
