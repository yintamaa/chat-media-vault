import io
from pathlib import Path
import stat
import tarfile
import tempfile
import unittest

import _testenv  # noqa: F401  (must precede project imports)
import restore


QQ = "com.tencent.qq/Data/Library/Application Support/QQ/sample/nt_data/File/同名 文件"
WX = "com.tencent.xinWeChat/Data/Documents/xwechat_files/fixture/msg/file/同名 文件"


def archive(folder, paths, old=False):
    p = folder / "payload.tar.gz"
    with tarfile.open(p, "w:gz") as tar:
        for name in paths:
            member = tarfile.TarInfo(name)
            member.size = 5
            member.mode = 0o600 if old else 0o640
            member.mtime = 123
            if not old:
                member.pax_headers["mtime"] = "123.987654321"
            tar.addfile(member, io.BytesIO(b"hello"))
    return p


class RestoreTest(unittest.TestCase):
    def test_both_apps_restore_and_retry_without_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload = archive(root, (QQ, WX))
            result = restore.extract(payload, root, set())
            self.assertEqual(result["restored"], 2)
            for name in (QQ, WX):
                p = root / name
                self.assertEqual(p.read_bytes(), b"hello")
                self.assertEqual(p.stat().st_mtime_ns, 123987654321)
                self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o640)
            (root / QQ).write_bytes(b"other")
            self.assertEqual(restore.extract(payload, root, set()), dict(restored=0, identical=1, conflicts=1))
            self.assertEqual((root / QQ).read_bytes(), b"other")

    def test_old_pack_and_unsafe_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload = archive(root, (QQ, WX + "/../../escape"))
            with self.assertRaises(ValueError):
                restore.extract(payload, root, set())
            self.assertFalse((root / QQ).exists())
            target = root / "other"
            target.mkdir()
            (root / QQ.split("/")[0]).symlink_to(target)
            result = restore.extract(archive(root, (QQ, WX), old=True), root, set())
            self.assertEqual(result, dict(restored=1, identical=0, conflicts=1))
            self.assertEqual(list(target.iterdir()), [])
            self.assertEqual((root / WX).stat().st_mtime_ns, 123000000000)


class DamagedPackTest(unittest.TestCase):
    def test_full_restore_skips_a_damaged_pack(self):
        import subprocess
        from unittest.mock import patch
        good = "chat-" + "a" * 32 + ".tar.gz.gpg"
        bad = "chat-" + "b" * 32 + ".tar.gz.gpg"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = archive(root, (QQ,))
            listing = [dict(server_filename=n, isdir=0, server_ctime=i) for i, n in enumerate((good, bad))]

            def fetch(vault, name, folder):
                (folder / name).write_bytes(b"x")
                return folder / name

            def decrypt(src, dest, passfile, home):
                if Path(src).name == bad:
                    raise subprocess.CalledProcessError(2, "gpg")
                Path(dest).write_bytes(source.read_bytes())

            out = root / "out"
            with patch.object(restore, "remote_files", return_value=listing), \
                    patch.object(restore, "fetch", side_effect=fetch), \
                    patch.object(restore, "decrypt", side_effect=decrypt):
                counts = restore.restore("ChatMediaArchive-" + "0" * 16, None, out, keyfile=root / "k")
                self.assertEqual((counts["restored"], counts["damaged"]), (1, 1))
                self.assertEqual((out / QQ).read_bytes(), b"hello")
                listing.pop(0)
                with self.assertRaisesRegex(ValueError, "所有附件包"):
                    restore.restore("ChatMediaArchive-" + "0" * 16, None, root / "out2", keyfile=root / "k")
