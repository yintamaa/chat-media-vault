import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import _testenv  # noqa: F401  (must precede project imports)
import rotate


class RetryTest(unittest.TestCase):
    def test_transient_transfer_failures_are_retried(self):
        calls = []

        def flaky(*args):
            calls.append(args)
            if len(calls) < 3:
                raise rotate.DriveError("bdpan download 未完成 (1)")
            return {}

        with patch.object(rotate, "drive", side_effect=flaky):
            self.assertEqual(rotate.transfer("download", "a", "b"), {})
        self.assertEqual(len(calls), 3)

    def test_authorisation_failures_are_not_retried(self):
        with patch.object(rotate, "drive", side_effect=rotate.DriveError("x", "authorization_required")) as drive:
            with self.assertRaises(rotate.DriveError):
                rotate.transfer("upload", "a", "b")
        drive.assert_called_once()

    def test_persistent_failure_gives_up(self):
        with patch.object(rotate, "drive", side_effect=rotate.DriveError("x")) as drive:
            with self.assertRaises(rotate.DriveError):
                rotate.transfer("upload", "a", "b")
        self.assertEqual(drive.call_count, len(rotate.RETRY_DELAYS) + 1)

    def test_corrupt_readback_is_downloaded_again(self):
        good = os.urandom(1000)
        digest = rotate.copy_hash(__import__("io").BytesIO(good))
        attempts = []

        def fake(command, source, target):
            attempts.append(source)
            (Path(target) / "p.gpg").write_bytes(b"bad" if len(attempts) == 1 else good)

        with tempfile.TemporaryDirectory() as tmp, patch.object(rotate, "drive", side_effect=fake):
            self.assertEqual(rotate.download("r", "p.gpg", Path(tmp), digest).read_bytes(), good)
        self.assertEqual(len(attempts), 2)

    def test_interrupted_directory_reads_are_retried(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a").mkdir()
            (root / "a" / "f.jpg").write_bytes(b"x")
            (root / "g.jpg").write_bytes(b"y")
            real = os.scandir
            hits = []

            def interrupted(path):
                if str(path).endswith("/a") and not hits:
                    hits.append(path)
                    raise InterruptedError(4, "Interrupted system call")
                return real(path)

            with patch("os.scandir", side_effect=interrupted):
                found = sorted(name for _, names in rotate.walk(root) for name in names)
            self.assertEqual(found, ["f.jpg", "g.jpg"])
            self.assertEqual(len(hits), 1)

            with patch("os.scandir", side_effect=PermissionError(1, "denied")):
                with self.assertRaises(PermissionError):
                    list(rotate.walk(root))


if __name__ == "__main__":
    unittest.main()
