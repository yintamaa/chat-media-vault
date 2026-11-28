import contextlib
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
import rotate


class RoundTrip(unittest.TestCase):
    def test_listing_returns_a_json_array(self):
        with patch("subprocess.run") as run:
            run.return_value.stdout = b"[]"
            run.return_value.returncode = 0
            self.assertEqual(rotate.drive("ls", "--limit", "1"), [])
            run.return_value.returncode = 1
            with self.assertRaises(RuntimeError):
                rotate.drive("ls")


    def test_retry_restore_and_rotation(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            tmp = Path(tmp).resolve()
            base = tmp / "containers"
            state = Path(tmp) / "state"
            remote = Path(tmp) / "remote"
            remote.mkdir()
            stack.enter_context(patch.object(rotate, "BASE", base))
            # Pin the macOS layout so the round trip also runs under WSL.
            stack.enter_context(patch.object(rotate, "WSL", False))
            stack.enter_context(patch.object(rotate, "PATTERNS", rotate.MAC_PATTERNS))
            stack.enter_context(patch.object(rotate, "STATE", state))
            stack.enter_context(patch("sys.argv", ["rotate", "init"]))
            rotate.main()
            folder = base / rotate.PATTERNS[0].replace("*", "fixture")
            folder.mkdir(parents=True)
            files = [folder / "keep.jpg", folder / "changed.jpg"]
            for f in files:
                f.write_bytes(os.urandom(8192))
            stale = time.time() + 100 * 86400
            with patch.object(time, "time", return_value=stale):
                rows = list(rotate.candidates())
            self.assertEqual(len(rows), 2)
            item, locked = rotate.pack(rows)
            self.assertEqual(locked, 0)
            package, entries = json.loads((item / "manifest.json").read_text())

            def cloud(command, *args):
                if command == "upload":
                    shutil.copy(args[-2], remote / package)
                elif command == "download":
                    shutil.copy(remote / package, Path(args[-1]) / package)
                else:
                    self.fail(command)

            db = sqlite3.connect(":memory:")
            db.execute("CREATE TABLE files(path PRIMARY KEY,sig,sha,pack,digest)")
            with patch.object(rotate, "drive", side_effect=OSError("offline")):
                with self.assertRaises(OSError):
                    rotate.finish(db, "/remote")
            self.assertTrue((item / package).exists())
            with patch.object(rotate, "drive", side_effect=cloud):
                rotate.finish(db, "/remote")
                self.assertEqual(db.execute("SELECT count(*) FROM files").fetchone()[0], 2)
                progress = json.loads((state / "status.json").read_text())
                entry = progress["recent_packs"][-1]
                self.assertEqual((entry["name"], entry["files"]), (package, 2))
                self.assertTrue({"pack_seconds", "upload_seconds", "verify_seconds"} <= entry.keys())
                self.assertIsNone(progress["current"])
                files[1].write_bytes(b"changed")
                with patch.object(time, "time", return_value=stale):
                    data = (remote / package).read_bytes()
                    (remote / package).write_bytes(b"corrupt")
                    with self.assertRaises(RuntimeError):
                        rotate.prune(db, "/remote", 90)
                    self.assertTrue(files[0].exists())
                    (remote / package).write_bytes(data)
                    rotate.prune(db, "/remote", 90)
                self.assertFalse(files[0].exists())
                self.assertEqual(files[1].read_bytes(), b"changed")
                rotate.check_contents(remote / package, entries)
            db.close()


if __name__ == "__main__":
    unittest.main()
