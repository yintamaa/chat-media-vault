import contextlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import _testenv  # noqa: F401  (must precede project imports)
import rotate


class Cloud:
    """In-memory stand-in for bdpan that records when each transfer ran."""

    def __init__(self, root, delay=0.0, fail_upload=None, hold=0.0, on_download=None):
        self.root, self.delay, self.fail_upload, self.hold = root, delay, fail_upload, hold
        self.on_download = on_download
        self.spans = []
        self.uploads = 0
        self.lock = threading.Lock()
        self.upload_began = threading.Condition(self.lock)
        self.last_upload_start = 0.0

    def __call__(self, command, *args):
        began = time.monotonic()
        if command == "upload":
            with self.lock:
                self.uploads += 1
                n = self.uploads
            if self.fail_upload == n:
                raise RuntimeError("bdpan upload 未完成 (network)")
            with self.lock:
                self.last_upload_start = time.monotonic()
                self.upload_began.notify_all()
            time.sleep(self.delay)
            shutil.copy(args[0], self.root / Path(args[1]).name)
        elif command == "ls":
            return []  # v2 pack numbering looks for taken names; the stand-in cloud starts empty
        elif command == "download":
            if self.on_download:
                self.on_download()
            # Hold the read-back open until another upload starts (bounded), so overlap
            # depends on the pipeline design rather than on how fast packing runs.
            with self.lock:
                self.upload_began.wait_for(lambda: self.last_upload_start > began, timeout=self.hold)
            shutil.copy(self.root / Path(args[0]).name, Path(args[1]) / Path(args[0]).name)
        else:
            raise AssertionError(command)
        with self.lock:
            self.spans.append((command, began, time.monotonic()))
        return {}


class PipelineTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.state = self.tmp / "state"
        self.base = self.tmp / "containers"
        (self.tmp / "cloud").mkdir()
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(rotate, "STATE", self.state))
        stack.enter_context(patch.object(rotate, "BASE", self.base))
        stack.enter_context(patch.object(rotate, "WSL", False))
        stack.enter_context(patch.object(rotate, "PATTERNS", rotate.MAC_PATTERNS))
        with patch("sys.argv", ["rotate", "init"]):
            rotate.main()
        folder = self.base / rotate.PATTERNS[0].replace("*", "account")
        folder.mkdir(parents=True)
        for i in range(8):
            (folder / f"{i}.jpg").write_bytes(os.urandom(4096))
        self.later = time.time() + 30 * 86400
        self.scan = rotate.candidates

    def index(self):
        db = sqlite3.connect(self.state / "index.sqlite")
        try:
            return db.execute("SELECT count(*), count(DISTINCT pack) FROM v2_files").fetchone()
        finally:
            db.close()

    def run_rotation(self, cloud, concurrent):
        config = json.loads((self.state / "config.json").read_text())
        config["concurrent_verify"] = concurrent
        (self.state / "config.json").write_text(json.dumps(config))
        with patch.object(rotate, "drive", side_effect=cloud), patch.object(rotate, "LIMIT", 2), \
                patch.object(rotate, "prepare_v2"), patch.object(rotate, "backup_key"), \
                patch.object(rotate, "candidates", side_effect=self.candidates):
            with contextlib.closing(rotate.connect()) as db:
                db.execute("CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY,sig TEXT,sha TEXT,pack TEXT,digest TEXT)")
                db.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT)")
                rotate.rotate(db, True)

    def candidates(self):
        # Age the fixtures without moving the clock that drives timings.
        with patch.object(time, "time", return_value=self.later):
            return iter(list(self.scan()))

    def test_both_modes_archive_everything_and_record_timings(self):
        for concurrent in (False, True):
            with self.subTest(concurrent=concurrent):
                with contextlib.closing(rotate.connect()) as db:
                    db.execute("DROP TABLE IF EXISTS v2_files")
                    db.execute("DROP TABLE IF EXISTS v2_packs")
                cloud = Cloud(self.tmp / "cloud", delay=0.05, hold=5.0 if concurrent else 0.05)
                self.run_rotation(cloud, concurrent)
                self.assertEqual(self.index(), (8, 4))
                self.assertEqual(rotate.queued(), [])
                progress = json.loads((self.state / "status.json").read_text())
                self.assertEqual((progress["state"], progress["run"]["packs"]), ("idle", 4))
                self.assertEqual(progress["activities"], {})
                entry = progress["recent_packs"][-1]
                self.assertTrue({"pack_seconds", "upload_seconds", "verify_seconds"} <= entry.keys())
                overlap = any(a[0] == "upload" and b[0] == "download" and a[1] < b[2] and b[1] < a[2]
                              for a in cloud.spans for b in cloud.spans)
                # Concurrent verification reads one pack back while the next uploads.
                self.assertEqual(overlap, concurrent)

    def test_external_media_resume_with_local_cloud(self):
        mount = self.tmp / "disk"
        work = mount / "work"
        work.mkdir(parents=True)
        self.base.rename(mount / "media")
        sqlite3.connect(work / "index.sqlite").close()
        spec = dict(volume=str(mount), uuid="fixture", workspace="work",
                    sources={"com.tencent.qq": "media"})
        (self.state / "storage.json").write_text(json.dumps(spec))
        with patch.object(Path, "is_mount", lambda p: p == mount), \
                patch("storage.volume_uuid", return_value="fixture"):
            with self.assertRaisesRegex(RuntimeError, "network"):
                self.run_rotation(Cloud(self.tmp / "cloud", fail_upload=2), False)
            self.assertTrue(rotate.queued())
            self.assertEqual(rotate.queue_dir(), work / "queue")
            self.run_rotation(Cloud(self.tmp / "cloud"), False)
            self.assertFalse(rotate.queued())
            with contextlib.closing(rotate.connect()) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM v2_files").fetchone(), (8,))
            self.assertFalse((self.state / "index.sqlite").exists())

    def test_failure_keeps_verified_packs_and_queues_the_rest(self):
        cloud = Cloud(self.tmp / "cloud", fail_upload=3)
        with self.assertRaisesRegex(RuntimeError, "network"):
            self.run_rotation(cloud, True)
        files, packs = self.index()
        # Packs verified before the failure stay indexed; at least the failed one is queued.
        self.assertIn(packs, (1, 2))
        self.assertEqual(files, 2 * packs)
        self.assertTrue(rotate.queued())
        # The next run resumes the queued packs and finishes the rest.
        self.run_rotation(Cloud(self.tmp / "cloud"), True)
        self.assertEqual(self.index(), (8, 4))
        self.assertEqual(rotate.queued(), [])

    def test_waits_for_in_flight_packs_to_release_space(self):
        pipeline = rotate.Pipeline("/remote")
        self.addCleanup(pipeline.close)
        pipeline.inflight = 100

        def release():
            time.sleep(0.3)
            with pipeline.lock:
                pipeline.inflight = 0

        threading.Thread(target=release).start()
        usage = shutil.disk_usage(self.state)
        with patch("shutil.disk_usage", return_value=usage._replace(free=150)):
            self.assertTrue(pipeline.room_for(100))   # waits for the release instead of deferring
            self.assertFalse(pipeline.room_for(200))  # nothing in flight: defer at once

    def test_verifier_start_failure_reaches_the_caller(self):
        with patch.object(rotate, "connect", side_effect=sqlite3.OperationalError("unable to open")), \
                patch.object(rotate, "upload", side_effect=lambda item, remote: dict(name="x", size=0)), \
                patch.object(rotate, "track"):
            pipeline = rotate.Pipeline("/remote", concurrent_verify=True)
            finished = []

            def drive():
                try:
                    for _ in range(3):
                        pipeline._put(pipeline.ready, Path("item"))
                    pipeline.close()
                except sqlite3.OperationalError:
                    finished.append(True)

            worker = threading.Thread(target=drive, daemon=True)
            worker.start()
            worker.join(10)
            self.assertEqual(finished, [True], "pipeline hung or swallowed the verifier error")

    def test_turning_the_switch_off_stops_overlap_from_the_next_pack(self):
        switched = []

        def turn_off():
            if not switched:
                config = json.loads((self.state / "config.json").read_text())
                (self.state / "config.json").write_text(json.dumps(dict(config, concurrent_verify=False)))
                switched.append(time.monotonic())

        cloud = Cloud(self.tmp / "cloud", delay=0.05, hold=0.3, on_download=turn_off)
        self.run_rotation(cloud, True)
        self.assertEqual(self.index(), (8, 4))
        downloads = [s for s in cloud.spans if s[0] == "download"]
        # A v2 read-back downloads the pack and then its manifest; the first one ends with the second download.
        late_uploads = [s for s in cloud.spans if s[0] == "upload" and s[1] > downloads[1][2]]
        # Once the first read-back has finished, no upload may run beside a read-back.
        for up in late_uploads:
            for down in downloads:
                self.assertFalse(up[1] < down[2] and down[1] < up[2], (up, down))
        self.assertTrue(late_uploads)

    def test_switch_is_read_live_from_config(self):
        pipeline = rotate.Pipeline("/remote")
        self.addCleanup(pipeline.close)
        config = self.state / "config.json"
        base = json.loads(config.read_text())
        self.assertFalse(pipeline._concurrent())
        config.write_text(json.dumps(dict(base, concurrent_verify=True)))
        self.assertTrue(pipeline._concurrent())
        config.write_text("{broken")
        self.assertFalse(pipeline._concurrent())
        config.write_text(json.dumps(base))

    def test_legacy_pending_slot_joins_the_queue(self):
        legacy = self.state / "pending"
        legacy.mkdir()
        (legacy / "manifest.json").write_text(json.dumps(["chat-old.tar.gz.gpg", []]))
        self.assertEqual([p.name for p in rotate.queued()], ["0-legacy"])
        self.assertFalse(legacy.exists())


if __name__ == "__main__":
    unittest.main()
