import ast
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import _testenv  # noqa: F401  (must precede project imports)
import install
import restore
import rotate
import vaultformat as vf

QQ_ACCOUNT = "nt_qq_0123456789abcdef"
WX_ACCOUNT = "wxid_abcdefgh1234_de72"
VERSION = "a" * 32


class V2Archive:
    """A v2 archive built with the real format code in a local folder that stands in for the cloud."""

    def __init__(self, root):
        self.root = root
        self.source = root / "source"
        self.cloud = root / "cloud"
        self.home = root / "gnupg"
        self.home.mkdir(mode=0o700)
        self.master = root / "recovery.key"
        self.master.write_text("device-master-key\n")
        self.gpg = vf.GPG(rotate.GPG, self.home, self.master)
        (self.cloud / restore.V2_ROOT).mkdir(parents=True)
        (self.cloud / restore.V2_ROOT / "FORMAT").write_bytes(vf.format_marker())
        self.seq = {}

    def escrow(self, master=None):
        """Upload the master key wrapped with an escrowed passphrase, as keys/ will hold it."""
        keys = self.cloud / restore.V2_ROOT / "keys"
        keys.mkdir(exist_ok=True)
        wrap = keys / f"recovery-key-auto-{VERSION}.passphrase"
        wrap.write_text("escrowed-wrapping-passphrase\n")
        subprocess.run(self.gpg.base + ["--passphrase-file", str(wrap), "--symmetric", "--output",
                                        str(keys / f"recovery-key-auto-{VERSION}.gpg"),
                                        str(master or self.master)], check=True, capture_output=True)

    def add(self, files, platform="mac", gpg=None, created_at=None):
        """Seal {rel: bytes} (all one group) into the cloud. Return the manifest."""
        b = vf.Batcher()
        for rel, data in files.items():
            path = self.source / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            b.add(rel, rotate.signature(path.lstat()))
        [(group, rows)] = b.drain()
        seq = self.seq[group] = self.seq.get(group, 0) + 1
        with tempfile.TemporaryDirectory(dir=self.root) as out, \
                patch.object(vf.time, "time", return_value=created_at or time.time()):
            manifest, _ = vf.seal(group, rows, lambda rel: self.source / rel, rotate.signature,
                                  gpg or self.gpg, out, platform + "0001", seq, platform)
            folder = self.cloud / restore.V2_ROOT / manifest["folder"]
            folder.mkdir(parents=True, exist_ok=True)
            for item in Path(out).iterdir():
                shutil.copy(item, folder / item.name)
        return manifest

    def remote_files(self, path):
        folder = self.cloud / path
        if not folder.is_dir():
            raise RuntimeError("bdpan ls 未完成 (not found)")
        return [dict(server_filename=p.name, isdir=int(p.is_dir())) for p in folder.iterdir()]

    def fetch(self, folder, name, dest):
        shutil.copy(self.cloud / folder / name, dest / name)
        return dest / name

    def patches(self):
        return patch.object(restore, "remote_files", self.remote_files), patch.object(restore, "fetch", self.fetch)


def qq(logical):
    return f"com.tencent.qq/Data/Library/Application Support/QQ/{QQ_ACCOUNT}/nt_data/{logical}"


def wx(logical):
    return f"com.tencent.xinWeChat/Data/Documents/xwechat_files/{WX_ACCOUNT}/msg/{logical}"


class RestoreV2Test(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()  # the temp folder itself sits behind a symlink on macOS
        self.archive = V2Archive(self.root)
        for p in self.archive.patches():
            p.start()
            self.addCleanup(p.stop)
        self.out = self.root / "out"

    def run_restore(self, **kwargs):
        kwargs.setdefault("keyfile", self.archive.master)
        return restore.restore(restore.V2_ROOT, kwargs.pop("pack", None), kwargs.pop("destination", self.out),
                               **kwargs)

    def standard(self):
        self.archive.add({qq("Pic/2025-05/Ori/a.jpg"): b"pic", qq("Ptt/2025-05/Ori/v.amr"): b"voice"})
        self.archive.add({qq("Pic/2025-06/Ori/b.jpg"): b"june"})
        self.archive.add({wx("attach/c0/2025-05/Img/w.dat"): b"wechat"})

    def test_everything_restores_to_its_original_relative_path(self):
        self.standard()
        counts = self.run_restore()
        self.assertEqual((counts["restored"], counts["damaged"]), (4, 0))
        self.assertEqual((self.out / qq("Ptt/2025-05/Ori/v.amr")).read_bytes(), b"voice")
        self.assertEqual((self.out / wx("attach/c0/2025-05/Img/w.dat")).read_bytes(), b"wechat")
        mtime = (self.archive.source / qq("Pic/2025-06/Ori/b.jpg")).stat().st_mtime_ns
        self.assertEqual((self.out / qq("Pic/2025-06/Ori/b.jpg")).stat().st_mtime_ns, mtime)
        again = self.run_restore()
        self.assertEqual((again["restored"], again["identical"]), (0, 4))

    def test_packs_whose_wanted_files_are_already_in_place_are_not_downloaded(self):
        self.standard()
        self.run_restore()
        fetched = []
        real = self.archive.fetch

        def counting(folder, name, dest):
            fetched.append(name)
            return real(folder, name, dest)

        with patch.object(restore, "fetch", counting):
            (self.out / qq("Ptt/2025-05/Ori/v.amr")).unlink()
            counts = self.run_restore()
        self.assertEqual((counts["restored"], counts["identical"]), (1, 3))
        self.assertEqual([n for n in fetched if n.endswith(".pack")], ["qq_2025-05_mac0001_p001.pack"])
        (self.out / qq("Pic/2025-06/Ori/b.jpg")).write_bytes(b"edited")  # different content is not "in place"
        counts = self.run_restore()
        self.assertEqual(counts["conflicts"], 1)

    def test_filters_by_product_month_and_kind(self):
        self.standard()
        counts = self.run_restore(product="qq", month="2025-05", kind="voice")
        self.assertEqual(counts["restored"], 1)
        restored = sorted(str(p.relative_to(self.out)) for p in self.out.rglob("*") if p.is_file())
        self.assertEqual(restored, [qq("Ptt/2025-05/Ori/v.amr")])
        year = self.run_restore(destination=self.root / "year", month="2025", account="nt_q-cdef")
        self.assertEqual(year["restored"], 3)
        with self.assertRaisesRegex(ValueError, "未找到"):
            self.run_restore(account="nobody")
        with self.assertRaisesRegex(ValueError, "--month"):
            self.run_restore(month="2025-1")

    def test_a_single_pack_by_name(self):
        self.standard()
        counts = self.run_restore(pack="qq_2025-06_mac0001_p001.pack")
        self.assertEqual(counts["restored"], 1)
        with self.assertRaisesRegex(ValueError, "不在此归档"):
            self.run_restore(pack="qq_2025-06_mac0001_p009.pack")

    def test_the_newest_copy_of_an_attachment_wins(self):
        rel = qq("Pic/2025-05/Ori/a.jpg")
        self.archive.add({rel: b"old"}, created_at=1000)
        self.archive.add({rel: b"new"}, created_at=2000)
        counts = self.run_restore()
        self.assertEqual((counts["restored"], counts["identical"], counts["conflicts"]), (1, 0, 0))
        self.assertEqual((self.out / rel).read_bytes(), b"new")

    def test_escrowed_keys_open_the_archive_without_a_local_key(self):
        self.standard()
        self.archive.escrow()
        counts = self.run_restore(keyfile=None)
        self.assertEqual(counts["restored"], 4)

    def test_without_any_key_restore_explains_what_is_missing(self):
        self.standard()
        with self.assertRaisesRegex(ValueError, "--key"):
            self.run_restore(keyfile=None)

    def test_packs_from_another_device_use_that_devices_escrowed_key(self):
        self.standard()
        other = self.root / "other.key"
        other.write_text("second-device-key\n")
        self.archive.add({qq("Pic/2025-07/Ori/c.jpg"): b"other device"},
                         gpg=vf.GPG(rotate.GPG, self.archive.home, other))
        partial = self.run_restore()
        self.assertEqual((partial["restored"], partial["damaged"]), (4, 1))
        self.archive.escrow(master=other)
        full = self.run_restore(destination=self.root / "full")
        self.assertEqual((full["restored"], full["damaged"]), (5, 0))

    def test_a_damaged_pack_is_skipped_and_the_rest_restored(self):
        self.standard()
        pack = self.archive.cloud / restore.V2_ROOT / "data/qq/nt_q-cdef/2025-06/qq_2025-06_mac0001_p001.pack"
        data = bytearray(pack.read_bytes())
        data[len(data) // 2] ^= 0xFF
        pack.write_bytes(bytes(data))
        counts = self.run_restore()
        self.assertEqual((counts["restored"], counts["damaged"]), (3, 1))
        self.assertFalse((self.out / qq("Pic/2025-06/Ori/b.jpg")).exists())

    def test_nothing_openable_is_an_error(self):
        self.standard()
        wrong = self.root / "wrong.key"
        wrong.write_text("not-the-key\n")
        with self.assertRaisesRegex(ValueError, "所有附件包"):
            self.run_restore(keyfile=wrong)

    def test_original_location_skips_packs_from_another_platform(self):
        self.archive.add({qq("Pic/2025-05/Ori/a.jpg"): b"mac"})
        self.archive.add({f"Tencent Files/{QQ_ACCOUNT}/nt_qq/nt_data/Pic/2025-05/Ori/w.jpg": b"win"},
                         platform="win")
        apps = self.root / "apps"
        with patch.object(rotate, "source_root", return_value=apps):
            counts = self.run_restore(destination=None)
        self.assertEqual((counts["restored"], counts["other_platform"]), (1, 1))
        self.assertEqual((apps / qq("Pic/2025-05/Ori/a.jpg")).read_bytes(), b"mac")
        # A separate folder takes both, each in its own platform's layout.
        counts = self.run_restore()
        self.assertEqual(counts["restored"], 2)
        self.assertEqual((self.out / f"Tencent Files/{QQ_ACCOUNT}/nt_qq/nt_data/Pic/2025-05/Ori/w.jpg")
                         .read_bytes(), b"win")

    def test_a_folder_without_a_v2_format_marker_is_refused(self):
        self.standard()
        (self.archive.cloud / restore.V2_ROOT / "FORMAT").write_text(json.dumps({"format": 3}))
        with self.assertRaisesRegex(ValueError, "格式版本 3"):
            self.run_restore()
        (self.archive.cloud / restore.V2_ROOT / "FORMAT").unlink()
        with self.assertRaisesRegex(ValueError, "FORMAT"):
            self.run_restore()

    def test_filters_are_refused_for_a_v1_vault(self):
        with self.assertRaisesRegex(ValueError, "仅适用于 v2"):
            restore.restore("ChatMediaArchive-" + "0" * 16, None, self.out, product="qq")


class LocalRelTest(unittest.TestCase):
    def test_round_trips_through_classify_on_both_platforms(self):
        for platform in ("mac", "win"):
            for product, account, logical in (("qq", QQ_ACCOUNT, "nt_data/Pic/2025-05/Ori/a.jpg"),
                                              ("wechat", WX_ACCOUNT, "msg/attach/c0/2025-05/Img/w.dat")):
                entry = vf.classify(vf.local_rel(platform, product, account, logical))
                self.assertEqual((entry.product, entry.account, entry.logical), (product, account, logical))

    def test_unsafe_manifest_paths_are_rejected(self):
        for account, logical in ((QQ_ACCOUNT, "nt_data/../../escape"), ("..", "nt_data/a"), ("a/b", "nt_data/a")):
            with self.assertRaises(ValueError):
                vf.local_rel("mac", "qq", account, logical)


class InstallTest(unittest.TestCase):
    def test_installed_scripts_include_every_project_module_they_import(self):
        here = Path(__file__).resolve().parent
        local = {p.stem for p in here.glob("*.py")}
        installed = {Path(name).stem for name in install.SCRIPTS if name.endswith(".py")}
        for name in installed:
            tree = ast.parse((here / f"{name}.py").read_text())
            imported = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import)
                        for alias in node.names}
            imported |= {node.module.split(".")[0] for node in ast.walk(tree)
                         if isinstance(node, ast.ImportFrom) and node.module}
            self.assertLessEqual(imported & local, installed, f"{name}.py imports a module install.py does not copy")


if __name__ == "__main__":
    unittest.main()
