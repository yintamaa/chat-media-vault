import contextlib
import ctypes
import hashlib
import io
import json
import os
from pathlib import Path
import signal
import sqlite3
import struct
import tarfile
import tempfile
import time
import unittest
import uuid
from unittest.mock import Mock, patch

import _testenv  # noqa: F401
import dashboard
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

    def test_blocked_directory_times_out_then_waits_for_manual_retry(self):
        (self.state / "recovery.key").write_bytes(b"fixture")
        (self.state / "config.json").write_text('{"local_retention_days": null}')
        with sqlite3.connect(self.work / "index.sqlite") as db:
            db.execute("INSERT INTO meta VALUES('completed_v2', ?)", (str(time.time()),))
        blocked = Mock(side_effect=lambda: time.sleep(1))
        previous = signal.getsignal(signal.SIGALRM)
        with patch.object(rotate.sys, "platform", "darwin"), patch.object(rotate, "DIRECTORY_TIMEOUT", 0.03), \
                patch.object(rotate.sys, "argv", ["rotate.py", "scheduled"]):
            with patch.object(Path, "iterdir", blocked), patch.object(rotate, "connect") as connect:
                with self.assertRaisesRegex(TimeoutError, "读取目录超时"):
                    rotate.main()
                blocked.assert_called_once()
                connect.assert_not_called()
            self.assertEqual(signal.getsignal(signal.SIGALRM), previous)
            self.assertEqual(signal.getitimer(signal.ITIMER_REAL)[0], 0)
            self.assertFalse(status.worker_running(self.state))
            self.assertEqual(status.load_worker(self.state)["state"], "failed")
            with patch.object(storage, "layout") as layout:
                rotate.main()
                rotate.main()
                data = status.build(self.state)
                self.assertTrue(data["schedule"]["access_paused"])
                self.assertIsNone(data["cloud"]["packs"])
                layout.assert_not_called()
            (self.state / "service-label").write_text("io.example.cmv")
            with patch.object(dashboard.subprocess, "run") as launch:
                dashboard.start_worker(self.state)
                launch.assert_called_once()
            rotate.main()
        self.assertFalse(status.worker_running(self.state))
        self.assertFalse(status.build(self.state)["schedule"]["access_paused"])
        self.assertEqual(status.load_worker(self.state)["state"], "idle")
        self.assertIsNone(status.load_worker(self.state)["error"])

    def test_denied_and_interrupted_access_each_make_only_one_attempt(self):
        (self.state / "recovery.key").write_bytes(b"fixture")
        retry = self.state / status.ACCESS_RETRY
        with patch.object(rotate.sys, "platform", "darwin"), patch("sys.argv", ["rotate", "scheduled"]):
            for error in (PermissionError, InterruptedError):
                with patch.object(Path, "iterdir", side_effect=error) as listing:
                    with self.assertRaises(error):
                        rotate.main()
                    self.assertFalse(retry.exists())
                    rotate.main()
                    listing.assert_called_once()
                retry.touch()
            os.utime(retry, (1, 1))
            with patch.object(rotate, "clean_workspace") as clean:
                rotate.main()
                self.assertFalse(retry.exists())
                clean.assert_not_called()
        self.assertTrue((self.state / status.ACCESS_PAUSE).exists())

    def test_scheduled_scan_retries_interrupted_children_without_replaying_the_root(self):
        (self.state / "recovery.key").write_bytes(b"fixture")
        root = self.root / "Video"
        month = root / "2026-04"
        month.mkdir(parents=True)
        (root / "first").touch()
        (month / "second").touch()
        seen, calls = [], []
        real = os.scandir

        def partial_read(path):
            with real(path) as entries:
                yield next(entries)
                raise InterruptedError(4, "Interrupted system call")

        def flaky(path):
            if path in (root, str(month)):
                calls.append(path)
                if path == str(month) and calls.count(path) == 1:
                    return contextlib.closing(partial_read(path))
            return real(path)

        def scan(db, force):
            for _, names in rotate.walk(root):
                seen.extend(names)

        with patch.object(rotate.sys, "platform", "darwin"), patch("sys.argv", ["rotate", "scheduled"]), \
                patch("os.scandir", side_effect=flaky), patch.object(rotate, "rotate", side_effect=scan):
            rotate.main()
        self.assertEqual(calls, [root, str(month), str(month)])
        self.assertEqual(seen, ["first", "second"])
        self.assertFalse((self.state / status.ACCESS_PAUSE).exists())

    def test_scheduled_scan_stops_at_first_root_error_or_failed_child_retries(self):
        root = self.root / "Emoji"
        child = root / "fixture"
        child.mkdir(parents=True)
        pause = self.state / status.ACCESS_PAUSE
        real = os.scandir
        token = rotate._mac_scheduled.set(True)
        self.addCleanup(rotate._mac_scheduled.reset, token)
        for target, error, expected in [(root, InterruptedError, 1), (child, PermissionError, 1),
                                        (child, TimeoutError, 1), (child, InterruptedError, 3)]:
            with self.subTest(target=target.name, error=error):
                pause.unlink(missing_ok=True)
                calls = []

                def blocked(path):
                    if Path(path) == target:
                        calls.append(path)
                        raise error()
                    return real(path)

                with patch("os.scandir", side_effect=blocked), patch.object(rotate.time, "sleep"):
                    with self.assertRaises(error):
                        list(rotate.walk(root, attempts=3))
                self.assertEqual(len(calls), expected)
                self.assertTrue(pause.is_file())

    def test_volume_access_denial_pauses_but_disconnect_does_not(self):
        (self.state / "recovery.key").write_bytes(b"fixture")
        marker = self.state / status.ACCESS_PAUSE
        with patch.object(rotate.sys, "platform", "darwin"), patch("sys.argv", ["rotate", "scheduled"]):
            with patch.object(storage, "disk", side_effect=FileNotFoundError):
                with self.assertRaises(storage.Unavailable):
                    rotate.main()
                self.assertFalse(marker.exists())
            with patch.object(storage, "disk", side_effect=PermissionError) as disk:
                with self.assertRaises(storage.Unavailable):
                    rotate.main()
                rotate.main()
                disk.assert_called_once()
                self.assertTrue(marker.exists())

    def test_transfer_timeout_still_retries_on_schedule(self):
        (self.state / "recovery.key").write_bytes(b"fixture")
        with patch.object(rotate.sys, "platform", "darwin"), patch("sys.argv", ["rotate", "scheduled"]), \
                patch.object(rotate, "rotate", side_effect=TimeoutError("network")) as worker:
            for _ in range(2):
                with self.assertRaisesRegex(TimeoutError, "network"):
                    rotate.main()
            self.assertEqual(worker.call_count, 2)
            self.assertFalse((self.state / status.ACCESS_PAUSE).exists())

    def test_directory_deadline_preserves_an_existing_timer(self):
        with patch.object(rotate.sys, "platform", "darwin"), \
                patch.object(signal, "getitimer", return_value=(2, 0)), patch.object(signal, "setitimer") as timer:
            self.assertEqual(rotate.interrupted_retry(lambda: 123), 123)
            timer.assert_not_called()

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


class AttachmentImage(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.app = "com.tencent.xinWeChat"
        self.disk = self.home / "external"
        self.target = self.home / "Library/Containers" / self.app / "Data/Documents/.ChatMediaVolume"
        self.media = self.target / "History" / self.app
        self.media.mkdir(parents=True)
        self.image = self.disk / "chat.sparsebundle"
        self.image.mkdir(parents=True)
        (self.disk / "work").mkdir()
        (self.disk / "work/index.sqlite").touch()
        self.source = {"image": self.image.name, "uuid": "inner"}
        self.spec = dict(volume=str(self.disk), workspace="work", uuid="outer", sources={self.app: self.source})
        self.mounts = {self.disk: "outer", self.target: "inner"}
        (self.home / "storage.json").write_text(json.dumps(self.spec))
        for item in [patch.object(Path, "home", return_value=self.home),
                     patch.object(Path, "is_mount", lambda path: path in self.mounts),
                     patch.object(storage, "volume_uuid", side_effect=lambda path: self.mounts[path])]:
            item.start()
            self.addCleanup(item.stop)

    def test_mounted_source_requires_both_volumes_and_canonical_tree(self):
        work, sources = storage.layout(self.home)
        self.assertEqual(work, self.disk / "work")
        self.assertEqual(sources, {self.app: self.target / "History"})
        for path in (self.target, self.disk):
            old = self.mounts.pop(path)
            with self.assertRaises(storage.Unavailable):
                storage.layout(self.home)
            self.mounts[path] = "different"
            with self.assertRaises(storage.Unavailable):
                storage.layout(self.home)
            self.mounts[path] = old
        self.assertEqual(storage.layout(self.home)[1], sources)
        self.media.rmdir()
        self.media.symlink_to(self.disk)
        with self.assertRaises(storage.Unavailable):
            storage.layout(self.home)

    def test_new_device_number_requires_same_contents_before_rebinding(self):
        path = self.media / "sample"
        path.write_bytes(b"abc")
        rel = self.app + "/sample"
        sig = rotate.signature(path.lstat())
        old = [sig[0] + 1, *sig[1:]]
        expected = hashlib.sha256(b"abc").hexdigest()
        with patch.object(rotate, "STATE", self.home), patch.object(rotate, "WSL", False), \
                sqlite3.connect(":memory:") as db:
            rotate.ensure_v2_tables(db)
            db.execute("INSERT INTO v2_files VALUES(?, ?, 'wrong', 'pack', 'folder')", (rel, json.dumps(old)))
            self.assertFalse(rotate.archived_after_remount(db, rel, sig))
            self.assertTrue(rotate.archived(db, rel, old, "v2_files"))
            db.execute("UPDATE v2_files SET sha=?", (expected,))
            self.mounts[self.target] = "replacement"
            with self.assertRaises(storage.Unavailable):
                rotate.archived_after_remount(db, rel, sig)
            self.mounts[self.target] = "inner"
            self.assertTrue(rotate.archived_after_remount(db, rel, sig))
            self.assertTrue(rotate.archived(db, rel, sig, "v2_files"))
            self.assertFalse(rotate.archived_after_remount(db, rel, [*sig[:2], 4, *sig[3:]]))

    def test_no_custom_mount_point_or_redirected_image(self):
        self.source["target"] = str(self.home)
        with self.assertRaises(ValueError):
            storage.image_paths(self.disk, self.app, self.source)
        self.image.rmdir()
        self.image.symlink_to(self.home)
        with self.assertRaises(storage.Unavailable):
            storage.layout(self.home)

    def test_no_overmount_or_detach_when_running(self):
        import media_volume
        with patch.object(media_volume, "hdiutil") as run:
            self.mounts.pop(self.target)
            with self.assertRaisesRegex(storage.Unavailable, "本机文件"):
                media_volume.operate(self.spec, "mount")
            run.assert_not_called()
            self.mounts[self.target] = "inner"
            with patch.object(media_volume, "check_backing"), patch.object(media_volume.subprocess, "run") as process:
                process.return_value.returncode = 0
                with self.assertRaisesRegex(storage.Unavailable, "先正常退出"):
                    media_volume.operate(self.spec, "eject")
            run.assert_not_called()

    def test_other_image_at_same_mount_is_not_ejected(self):
        import media_volume
        import plistlib
        info = {"images": [{"image-path": "other", "system-entities": [{"mount-point": str(self.target)}]}]}
        with patch.object(media_volume, "hdiutil", return_value=plistlib.dumps(info)) as run:
            with self.assertRaisesRegex(storage.Unavailable, "不匹配"):
                media_volume.operate(self.spec, "eject")
            run.assert_called_once_with("info", "-plist")
