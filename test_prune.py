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


class PruneTest(unittest.TestCase):
    """Cleanup trusts a cloud listing plus a small sample of full downloads."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.state, self.base, self.cloud = root / "state", root / "containers", root / "cloud"
        self.cloud.mkdir()
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        for name, value in (("STATE", self.state), ("BASE", self.base), ("WSL", False),
                            ("PATTERNS", rotate.MAC_PATTERNS)):
            stack.enter_context(patch.object(rotate, name, value))
        with patch("sys.argv", ["rotate", "init"]):
            rotate.main()
        folder = self.base / rotate.PATTERNS[0].replace("*", "account")
        folder.mkdir(parents=True)
        self.files = []
        for i in range(6):
            f = folder / f"{i}.jpg"
            f.write_bytes(os.urandom(2048))
            self.files.append(f)
        self.later = time.time() + 100 * 86400
        self.downloads = []
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.execute("CREATE TABLE files(path PRIMARY KEY,sig,sha,pack,digest)")
        stack.enter_context(patch.object(rotate, "drive", side_effect=self.drive))
        with patch.object(time, "time", return_value=self.later):
            rows = list(rotate.candidates())
        for i in range(0, 6, 2):  # three packs of two files
            item, _ = rotate.pack(rows[i:i + 2])
            rotate.verify(rotate.upload(item, "vault"), "vault", self.db)
        self.packs = sorted(p.name for p in self.cloud.iterdir())

    def drive(self, command, *args):
        if command == "upload":
            shutil.copy(args[0], self.cloud / Path(args[1]).name)
        elif command == "download":
            self.downloads.append(Path(args[0]).name)
            shutil.copy(self.cloud / Path(args[0]).name, Path(args[1]))
        elif command == "ls":
            return [dict(server_filename=p.name, size=p.stat().st_size, isdir=0) for p in self.cloud.iterdir()]
        else:
            raise AssertionError(command)
        return {}

    def prune(self):
        self.downloads.clear()
        with patch.object(time, "time", return_value=self.later):
            rotate.prune(self.db, "vault", 30)

    def test_only_a_sample_is_downloaded(self):
        with patch.object(rotate, "PRUNE_SAMPLE", 1):
            self.prune()
        self.assertEqual(len(self.downloads), 1)
        self.assertFalse(any(f.exists() for f in self.files))

    def test_missing_pack_keeps_files_and_is_archived_again(self):
        lost = self.packs[0]
        (self.cloud / lost).unlink()
        with self.assertRaisesRegex(RuntimeError, "1 个包缺失"):
            self.prune()
        remaining = {p for (p,) in self.db.execute("SELECT DISTINCT pack FROM files")}
        self.assertNotIn(lost, remaining)
        self.assertEqual(sum(f.exists() for f in self.files), 2)
        # Files that left the index are candidates again on the next run.
        with patch.object(time, "time", return_value=self.later):
            pending = [rel for rel, sig in rotate.candidates() if not rotate.archived(self.db, rel, sig)]
        self.assertEqual(len(pending), 2)

    def test_size_change_is_treated_as_missing(self):
        target = self.cloud / self.packs[1]
        target.write_bytes(target.read_bytes() + b"x")
        with self.assertRaises(RuntimeError):
            self.prune()
        self.assertEqual(sum(f.exists() for f in self.files), 2)

    def test_a_failed_sample_marks_the_pack_lost_and_deletes_nothing(self):
        bad = self.cloud / self.packs[2]
        bad.write_bytes(os.urandom(bad.stat().st_size))  # same size, different content
        with patch.object(rotate, "PRUNE_SAMPLE", 3), self.assertRaisesRegex(RuntimeError, "缺失或损坏"):
            self.prune()
        self.assertTrue(all(f.exists() for f in self.files))
        remaining = {p for (p,) in self.db.execute("SELECT DISTINCT pack FROM files")}
        self.assertEqual(remaining, set(self.packs[:2]))  # the bad pack will be archived again

    def test_originals_already_cleaned_are_recorded_as_lost(self):
        pack = self.packs[0]
        members = [rel for (rel,) in self.db.execute("SELECT path FROM files WHERE pack=?", (pack,))]
        rotate.locate(members[0]).unlink()  # cleaned up by an earlier run
        (self.cloud / pack).unlink()
        with self.assertRaisesRegex(RuntimeError, "1 个附件的本机原件此前已清理"):
            self.prune()
        self.assertEqual(self.db.execute("SELECT path FROM lost_files").fetchall(), [(members[0],)])
        self.assertTrue(rotate.locate(members[1]).exists())

    def test_packs_without_a_recorded_size_are_backfilled(self):
        self.db.execute("DELETE FROM packs")
        self.prune()
        self.assertEqual(self.db.execute("SELECT count(*) FROM packs WHERE verified_at IS NULL").fetchone()[0], 3)
        self.assertFalse(any(f.exists() for f in self.files))


if __name__ == "__main__":
    unittest.main()
