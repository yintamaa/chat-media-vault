import contextlib
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

import _testenv  # noqa: F401  (must precede project imports)
import restore
import rotate

QQ_ACCOUNT = "nt_qq_0123456789abcdef"
WX_ACCOUNT = "wxid_abcdefgh1234_de72"


class Drive:
    """A bdpan stand-in over a local folder, following its rules for nested paths and name clashes."""

    def __init__(self, root):
        self.root = root
        self.uploads = []

    def __call__(self, command, *args):
        if command == "upload":
            source, remote = Path(args[0]), self.root / args[1]
            remote.parent.mkdir(parents=True, exist_ok=True)
            if remote.exists():
                if remote.read_bytes() == source.read_bytes():
                    return {}  # bdpan reuses an identical upload
                remote = remote.with_name(remote.stem + "(1)" + remote.suffix)  # and renames a clash
            shutil.copy(source, remote)
            self.uploads.append(args[1])
            return {}
        if command == "download":
            remote = self.root / args[0]
            if not remote.is_file():
                raise rotate.DriveError("bdpan download 未完成 (31066)")
            shutil.copy(remote, Path(args[1]) / remote.name)
            return {}
        if command == "ls":
            folder = self.root if not args or args[0].startswith("--") else self.root / args[0]
            if not folder.is_dir():
                raise rotate.DriveError("bdpan ls 未完成 (-9)")
            return [dict(server_filename=p.name, isdir=int(p.is_dir()), size=p.stat().st_size if p.is_file() else 0)
                    for p in sorted(folder.iterdir())]
        if command == "mkdir":
            (self.root / args[0]).mkdir(parents=True, exist_ok=True)
            return {}
        raise AssertionError(command)


class V2Harness(unittest.TestCase):
    """A worker state, fake app folders and a bdpan stand-in for full v2 runs."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.state = self.tmp / "state"
        self.base = self.tmp / "containers"
        self.drive = Drive(self.tmp / "cloud")
        self.drive.root.mkdir()
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(rotate, "STATE", self.state))
        stack.enter_context(patch.object(rotate, "BASE", self.base))
        stack.enter_context(patch.object(rotate, "WSL", False))
        stack.enter_context(patch.object(rotate, "PATTERNS", rotate.MAC_PATTERNS))
        with patch("sys.argv", ["rotate", "init"]):
            rotate.main()
        self.later = time.time() + 30 * 86400
        self.scan = rotate.candidates

    def write(self, rel, data):
        path = self.base / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def qq(self, logical):
        return f"com.tencent.qq/Data/Library/Application Support/QQ/{QQ_ACCOUNT}/nt_data/{logical}"

    def wx(self, logical):
        return f"com.tencent.xinWeChat/Data/Documents/xwechat_files/{WX_ACCOUNT}/msg/{logical}"

    def candidates(self):
        with patch.object(time, "time", return_value=self.later):
            return iter(list(self.scan()))

    def run_rotation(self, force=True, retention=None, days_later=0):
        config = json.loads((self.state / "config.json").read_text())
        config["local_retention_days"] = retention
        (self.state / "config.json").write_text(json.dumps(config))
        real = time.time
        # Moving the clock ages the fixtures for cleanup; their change times cannot be set back.
        clock = patch.object(time, "time", side_effect=lambda: real() + days_later * 86400)
        with patch.object(rotate, "drive", side_effect=self.drive), patch.object(rotate, "backup_key"), \
                patch.object(rotate, "candidates", side_effect=self.candidates), clock, \
                contextlib.closing(rotate.connect()) as db:
            db.execute("CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY,sig TEXT,sha TEXT,pack TEXT,digest TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT)")
            rotate.ensure_pack_table(db)
            rotate.rotate(db, force)

    def query(self, sql, *params):
        with contextlib.closing(sqlite3.connect(self.state / "index.sqlite")) as db:
            return db.execute(sql, params).fetchall()

    def cloud_packs(self):
        return sorted(str(p.relative_to(self.drive.root / rotate.V2_ROOT))
                      for p in (self.drive.root / rotate.V2_ROOT).rglob("*.pack"))

    def restore_all(self, destination):
        with patch.object(restore, "remote_files", lambda path: rotate.list_remote(path)), \
                patch.object(rotate, "drive", side_effect=self.drive):
            return restore.restore(restore.V2_ROOT, None, destination, keyfile=self.state / "recovery.key")



class V2RotateTest(V2Harness):
    def test_a_run_archives_everything_in_the_v2_layout_and_restores_byte_for_byte(self):
        sources = {self.qq("Pic/2025-05/Ori/a.jpg"): os.urandom(5000), self.qq("Ptt/2025-05/Ori/v.amr"): b"voice",
                   self.qq("Pic/2025-06/Ori/b.jpg"): os.urandom(3000),
                   self.wx("attach/c0/2025-05/Img/w.dat"): os.urandom(2000)}
        for rel, data in sources.items():
            self.write(rel, data)
        self.run_rotation()
        device = (self.state / "device-id").read_text().strip()
        self.assertRegex(device, r"^mac[0-9a-f]{4}$")
        self.assertEqual(self.cloud_packs(), [
            f"data/qq/nt_q-cdef/2025-05/qq_2025-05_{device}_p001.pack",
            f"data/qq/nt_q-cdef/2025-06/qq_2025-06_{device}_p001.pack",
            f"data/wechat/wxid-de72/2025-05/wechat_2025-05_{device}_p001.pack"])
        root = self.drive.root / rotate.V2_ROOT
        self.assertEqual(json.loads((root / "FORMAT").read_text())["format"], 2)
        self.assertTrue((root / "devices" / f"{device}.txt").is_file())
        self.assertEqual(self.query("SELECT count(*), count(DISTINCT pack) FROM v2_files"), [(4, 3)])
        self.assertTrue(self.query("SELECT value FROM meta WHERE key='completed_v2'"))
        self.assertEqual(rotate.queued(), [])
        counts = self.restore_all(self.tmp / "restored")
        self.assertEqual((counts["restored"], counts["damaged"]), (4, 0))
        for rel, data in sources.items():
            self.assertEqual((self.tmp / "restored" / rel).read_bytes(), data, rel)

    def test_the_next_run_uploads_only_new_attachments_as_a_new_pack(self):
        self.write(self.qq("Pic/2025-05/Ori/a.jpg"), b"first")
        self.run_rotation()
        uploads = len(self.drive.uploads)
        self.write(self.qq("Pic/2025-05/Ori/c.jpg"), b"added later")
        self.run_rotation()
        device = (self.state / "device-id").read_text().strip()
        self.assertEqual([p.rsplit("/", 1)[1] for p in self.cloud_packs()],
                         [f"qq_2025-05_{device}_p001.pack", f"qq_2025-05_{device}_p002.pack"])
        self.assertEqual(len(self.drive.uploads) - uploads, 2)  # one pack and its manifest
        self.assertEqual(self.query("SELECT count(*) FROM v2_files"), [(2,)])

    def test_a_number_taken_in_the_cloud_is_skipped(self):
        self.write(self.qq("Pic/2025-05/Ori/a.jpg"), b"x")
        device = rotate.device_id()
        folder = self.drive.root / rotate.V2_ROOT / "data/qq/nt_q-cdef/2025-05"
        folder.mkdir(parents=True)
        (folder / f"qq_2025-05_{device}_p001.pack").write_bytes(b"left by an index that was lost")
        self.run_rotation()
        self.assertIn(f"qq_2025-05_{device}_p002.pack", os.listdir(folder))
        self.assertEqual(self.query("SELECT pack FROM v2_files"), [(f"qq_2025-05_{device}_p002.pack",)])

    def test_a_scheduled_check_runs_the_migration_even_after_a_recent_v1_run(self):
        self.write(self.qq("Pic/2025-05/Ori/a.jpg"), b"x")
        with contextlib.closing(rotate.connect()) as db:
            db.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT)")
            with db:
                db.execute("INSERT INTO meta VALUES('completed',?)", (str(time.time()),))
        self.run_rotation(force=False)
        self.assertEqual(self.query("SELECT count(*) FROM v2_files"), [(1,)])
        uploads = len(self.drive.uploads)
        self.run_rotation(force=False)  # now complete for the week
        self.assertEqual(len(self.drive.uploads), uploads)

    def test_a_switched_baidu_account_stops_the_run(self):
        self.write(self.qq("Pic/2025-05/Ori/a.jpg"), b"x")
        self.run_rotation()
        shutil.rmtree(self.drive.root / rotate.V2_ROOT)
        with self.assertRaises(rotate.DriveError):
            self.run_rotation()
        self.assertFalse((self.drive.root / rotate.V2_ROOT).exists())  # nothing recreated silently

    def test_a_newer_format_in_the_cloud_stops_the_run(self):
        root = self.drive.root / rotate.V2_ROOT
        root.mkdir()
        (root / "FORMAT").write_text(json.dumps({"format": 3}))
        self.write(self.qq("Pic/2025-05/Ori/a.jpg"), b"x")
        with self.assertRaisesRegex(RuntimeError, "格式版本为 3"):
            self.run_rotation()

    def test_a_leftover_v1_pack_still_finishes_in_the_v1_vault(self):
        rel = self.qq("Pic/2025-05/Ori/old.jpg")
        self.write(rel, b"v1 era")
        with patch.object(time, "time", return_value=self.later):
            rows = list(self.scan())
        item, _ = rotate.pack(rows)
        name = json.loads((item / "manifest.json").read_text())[0]
        self.run_rotation()
        config = json.loads((self.state / "config.json").read_text())
        self.assertTrue((self.drive.root / f"ChatMediaArchive-{config['archive_id']}" / name).is_file())
        self.assertEqual(self.query("SELECT count(*) FROM files"), [(1,)])
        self.assertEqual(self.query("SELECT count(*) FROM v2_files"), [(1,)])  # and it joins v2 as well


class V2CleanupTest(V2Harness):
    """Local cleanup on the v2 index: per pack as it is verified, and a sweep for earlier packs."""

    def fixtures(self):
        data = {self.qq("Pic/2025-05/Ori/a.jpg"): os.urandom(3000), self.qq("Pic/2025-06/Ori/b.jpg"): os.urandom(2000),
                self.wx("attach/c0/2025-05/Img/w.dat"): os.urandom(1000)}
        for rel, content in data.items():
            self.write(rel, content)
        return data

    def remaining(self, data):
        return sorted(rel for rel in data if (self.base / rel).exists())

    def test_old_originals_go_as_each_pack_is_verified_and_restore_intact(self):
        data = self.fixtures()
        self.run_rotation(retention=30, days_later=100)
        self.assertEqual(self.remaining(data), [])
        run = json.loads((self.state / "status.json").read_text())["run"]
        self.assertEqual((run["cleaned_files"], run["cleaned_bytes"]), (3, 6000))
        self.restore_all(self.tmp / "back")
        for rel, content in data.items():
            self.assertEqual((self.tmp / "back" / rel).read_bytes(), content)

    def test_originals_newer_than_the_retention_stay(self):
        data = self.fixtures()
        self.run_rotation(retention=30, days_later=10)
        self.assertEqual(self.remaining(data), sorted(data))
        self.assertEqual(self.query("SELECT count(*) FROM v2_files"), [(3,)])

    def test_cleanup_off_keeps_everything(self):
        data = self.fixtures()
        self.run_rotation(retention=None, days_later=100)
        self.assertEqual(self.remaining(data), sorted(data))

    def test_an_original_that_no_longer_matches_the_archive_is_never_deleted(self):
        path = self.write(self.qq("Pic/2025-05/Ori/a.jpg"), b"archived")
        sig = rotate.signature(path.lstat())
        sha = hashlib.sha256(b"archived").hexdigest()
        path.write_bytes(b"edited!!")  # same size, new content and times
        self.assertFalse(rotate.delete_original(path, sig, sha))
        os.utime(path, ns=(sig[3], sig[3]))
        self.assertFalse(rotate.delete_original(path, rotate.signature(path.lstat()), sha))  # hash still differs
        self.assertEqual(path.read_bytes(), b"edited!!")
        same = self.write(self.qq("Pic/2025-05/Ori/b.jpg"), b"kept as is")
        self.assertTrue(rotate.delete_original(same, rotate.signature(same.lstat()),
                                               hashlib.sha256(b"kept as is").hexdigest()))
        self.assertFalse(same.exists())

    def test_the_sweep_cleans_files_archived_by_earlier_runs(self):
        data = self.fixtures()
        self.run_rotation()
        uploads = len(self.drive.uploads)
        self.run_rotation(retention=30, days_later=100)
        self.assertEqual(len(self.drive.uploads), uploads)  # nothing new to archive
        self.assertEqual(self.remaining(data), [])

    def test_the_sweep_keeps_files_whose_pack_or_manifest_is_missing(self):
        data = self.fixtures()
        self.run_rotation()
        [manifest] = (self.drive.root / rotate.V2_ROOT).rglob("qq_2025-06_*.manifest")
        manifest.unlink()
        with patch.object(rotate, "pack_v2", return_value=(None, 0)), \
                self.assertRaisesRegex(RuntimeError, "缺失"):
            self.run_rotation(retention=30, days_later=100)
        self.assertEqual(self.remaining(data), [self.qq("Pic/2025-06/Ori/b.jpg")])
        self.assertEqual(self.query("SELECT count(*) FROM v2_files WHERE pack LIKE 'qq_2025-06_%'"), [(0,)])


if __name__ == "__main__":
    unittest.main()
