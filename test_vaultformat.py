import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest

import _testenv  # noqa: F401  (must precede project imports)
import rotate
import vaultformat as vf

MAC_QQ = "com.tencent.qq/Data/Library/Application Support/QQ/nt_qq_0123456789abcdef/nt_data"
MAC_WX = "com.tencent.xinWeChat/Data/Documents/xwechat_files/wxid_abcdefgh1234_de72/msg"


class ClassifyTest(unittest.TestCase):
    def test_qq_on_macos_and_windows_share_the_logical_path(self):
        mac = vf.classify(f"{MAC_QQ}/Pic/2025-05/Ori/a.jpg")
        win = vf.classify("Tencent Files/nt_qq_0123456789abcdef/nt_qq/nt_data/Pic/2025-05/Ori/a.jpg")
        self.assertEqual(mac, win)
        self.assertEqual(mac, vf.Entry("qq", "nt_qq_0123456789abcdef", "nt_data/Pic/2025-05/Ori/a.jpg",
                                       "2025-05", "image", None))

    def test_qq_kinds_and_undated_stickers(self):
        self.assertEqual(vf.classify(f"{MAC_QQ}/Ptt/2026-01/Ori/v.amr").kind, "voice")
        sticker = vf.classify("com.tencent.qq/Data/Library/Application Support/QQ/global/nt_data/"
                              "Emoji/emoji-resource/sysface_res/static/1.png")
        self.assertEqual((sticker.account, sticker.month, sticker.kind), ("global", "undated", "sticker"))
        self.assertEqual(vf.classify(f"{MAC_QQ}/File/Thumb/x.png").month, "undated")

    def test_wechat_attachments_record_the_conversation(self):
        entry = vf.classify(f"{MAC_WX}/attach/0f1e2d3c4b5a69788796a5b4c3d2e1f0/2026-10/Img/p.dat")
        self.assertEqual(entry, vf.Entry("wechat", "wxid_abcdefgh1234_de72",
                                         "msg/attach/0f1e2d3c4b5a69788796a5b4c3d2e1f0/2026-10/Img/p.dat",
                                         "2026-10", "image", "0f1e2d3c4b5a69788796a5b4c3d2e1f0"))
        forwarded = vf.classify(f"{MAC_WX}/attach/c0/2026-09/Rec/r1/Img/q.dat")
        self.assertEqual((forwarded.month, forwarded.kind), ("2026-09", "image"))
        video = vf.classify("xwechat_files/wxid_x/msg/video/2026-03/v.mp4")
        self.assertEqual((video.month, video.kind, video.conversation), ("2026-03", "video", None))

    def test_unknown_paths_are_rejected_rather_than_misfiled(self):
        for rel in ("com.tencent.qq/elsewhere/a.jpg", "xwechat_files/wxid_x/db/a"):
            with self.assertRaises(ValueError, msg=rel):
                vf.classify(rel)

    def test_a_stray_file_under_a_known_root_is_filed_as_undated_rather_than_stopping_the_run(self):
        entry = vf.classify(f"{MAC_WX}/attach/loose.dat")
        self.assertEqual((entry.month, entry.kind, entry.conversation), ("undated", "other", None))

    def test_month_like_names_outside_the_calendar_are_not_months(self):
        self.assertEqual(vf.classify(f"{MAC_QQ}/Pic/2025-13/a.jpg").month, "undated")


class NamingTest(unittest.TestCase):
    def test_account_folders_hide_long_ids_and_keep_short_names(self):
        self.assertEqual(vf.account_dir("wxid_abcdefgh1234_de72"), "wxid-de72")
        self.assertEqual(vf.account_dir("global"), "global")
        self.assertRegex(vf.account_dir("张三的账号"), r"^acct-[0-9a-f]{8}$")
        self.assertNotEqual(vf.account_dir("张三的账号"), vf.account_dir("李四的账号"))

    def test_pack_names_and_folders(self):
        self.assertEqual(vf.pack_stem("wechat", "2026-10", "mac3f9a", 7), "wechat_2026-10_mac3f9a_p007")
        self.assertEqual(vf.remote_folder("wechat", "wxid_abcdefgh1234_de72", "2026-10"),
                         "data/wechat/wxid-de72/2026-10")
        self.assertRegex(vf.new_device_id("mac"), r"^mac[0-9a-f]{4}$")

    def test_sequence_continues_after_this_devices_packs_only(self):
        existing = ["qq_2025-05_mac3f9a_p001", "qq_2025-05_mac3f9a_p004", "qq_2025-05_win0001_p009",
                    "qq_2025-06_mac3f9a_p020"]
        self.assertEqual(vf.next_sequence(existing, "qq", "2025-05", "mac3f9a"), 5)
        self.assertEqual(vf.next_sequence(existing, "qq", "2025-07", "mac3f9a"), 1)

    def test_format_marker_is_plain_versioned_json(self):
        self.assertEqual(json.loads(vf.format_marker()), {"format": 2, "app": "chat-media-vault"})


def sig(size):
    return [0, 0, size, 0, 0]


class BatcherTest(unittest.TestCase):
    def test_batches_never_mix_accounts_or_months(self):
        b = vf.Batcher()
        for rel in (f"{MAC_QQ}/Pic/2025-05/a", f"{MAC_QQ}/Video/2025-05/b", f"{MAC_QQ}/Pic/2025-06/c",
                    f"{MAC_WX}/video/2025-05/d"):
            self.assertEqual(b.add(rel, sig(1)), [])
        groups = {group: [rel.rsplit("/", 1)[1] for rel, _, _ in rows] for group, rows in b.drain()}
        self.assertEqual(groups, {("qq", "nt_qq_0123456789abcdef", "2025-05"): ["a", "b"],
                                  ("qq", "nt_qq_0123456789abcdef", "2025-06"): ["c"],
                                  ("wechat", "wxid_abcdefgh1234_de72", "2025-05"): ["d"]})
        self.assertEqual(b.drain(), [])

    def test_size_and_count_limits_close_a_batch(self):
        b = vf.Batcher(batch=10, limit=3)
        rel = f"{MAC_QQ}/Pic/2025-05/"
        self.assertEqual(b.add(rel + "a", sig(6)), [])
        closed = b.add(rel + "b", sig(6))
        self.assertEqual([[r[0].rsplit("/", 1)[1] for r in rows] for _, rows in closed], [["a"]])
        for name in "cd":
            self.assertEqual(b.add(rel + name, sig(1)), [])
        closed = b.add(rel + "e", sig(1))
        self.assertEqual([[r[0].rsplit("/", 1)[1] for r in rows] for _, rows in closed], [["b", "c", "d"]])

    def test_an_oversized_attachment_gets_its_own_batch(self):
        b = vf.Batcher(batch=10)
        rel = f"{MAC_QQ}/Video/2025-05/"
        b.add(rel + "small", sig(1))
        closed = b.add(rel + "huge", sig(50))
        self.assertEqual([[r[0].rsplit("/", 1)[1] for r in rows] for _, rows in closed], [["small"]])
        self.assertEqual([[r[0].rsplit("/", 1)[1] for r in rows] for _, rows in b.drain()], [["huge"]])


class SealTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()  # the temp folder itself sits behind a symlink on macOS
        self.source = self.root / "containers"
        self.out = self.root / "out"
        self.out.mkdir()
        home = self.root / "gnupg"
        home.mkdir(mode=0o700)
        self.master = self.root / "recovery.key"
        self.master.write_text("master-passphrase-for-tests\n")
        self.gpg = vf.GPG(rotate.GPG, home, self.master)

    def write(self, logical, data):
        rel = f"{MAC_QQ}/{logical}"
        path = self.source / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return rel, rotate.signature(path.lstat())

    def locate(self, rel):
        return self.source / rel

    def seal(self, items, seq=1):
        b = vf.Batcher()
        for rel, s in items:
            b.add(rel, s)
        [(group, rows)] = b.drain()
        return vf.seal(group, rows, self.locate, rotate.signature, self.gpg, self.out, "mac3f9a", seq, "mac")

    def test_round_trip_and_manual_recovery_with_gnupg_alone(self):
        items = [self.write("Pic/2025-05/Ori/a.jpg", b"a" * 1000), self.write("Ptt/2025-05/Ori/v.amr", b"voice")]
        manifest, locked = self.seal(items)
        self.assertEqual(locked, 0)
        stem = "qq_2025-05_mac3f9a_p001"
        self.assertEqual(sorted(p.name for p in self.out.iterdir()), [stem + ".manifest", stem + ".pack"])
        opened = self.gpg.open_manifest(self.out / (stem + ".manifest"))
        self.assertEqual(opened, json.loads(json.dumps(manifest)))
        self.assertEqual((opened["folder"], opened["account_dir"], opened["device"]),
                         ("data/qq/nt_q-cdef/2025-05", "nt_q-cdef", "mac3f9a"))
        self.assertEqual([(f["path"], f["kind"], f["local"]) for f in opened["files"]],
                         [("nt_data/Pic/2025-05/Ori/a.jpg", "image", items[0][0]),
                          ("nt_data/Ptt/2025-05/Ori/v.amr", "voice", items[1][0])])
        vf.check_pack(self.out / (stem + ".pack"), opened, self.gpg)
        # The documented manual path: the pack key from the manifest opens the pack with plain gpg and tar.
        plain = subprocess.run(self.gpg.base + ["--passphrase", opened["pack_key"], "--decrypt",
                                                str(self.out / (stem + ".pack"))], capture_output=True, check=True)
        extracted = self.root / "manual.tar.gz"
        extracted.write_bytes(plain.stdout)
        with tarfile.open(extracted) as tar:
            self.assertEqual(tar.extractfile("nt_data/Pic/2025-05/Ori/a.jpg").read(), b"a" * 1000)

    def test_pack_and_manifest_use_different_keys(self):
        manifest, _ = self.seal([self.write("Pic/2025-05/a.jpg", b"x")])
        pack = self.out / manifest["pack"]
        with_master = subprocess.run(self.gpg.base + ["--passphrase-file", str(self.master), "--decrypt", str(pack)],
                                     capture_output=True)
        self.assertNotEqual(with_master.returncode, 0)
        self.assertNotIn(b"pack_key", (self.out / pack.name.replace(".pack", ".manifest")).read_bytes())

    def test_wrong_master_key_cannot_open_the_manifest(self):
        manifest, _ = self.seal([self.write("Pic/2025-05/a.jpg", b"x")])
        other = self.root / "other.key"
        other.write_text("someone-else\n")
        stranger = vf.GPG(rotate.GPG, self.gpg.base[self.gpg.base.index("--homedir") + 1], other)
        with self.assertRaises(RuntimeError):
            stranger.open_manifest(self.out / manifest["pack"].replace(".pack", ".manifest"))

    def test_check_pack_detects_damage(self):
        manifest, _ = self.seal([self.write("Pic/2025-05/a.jpg", os.urandom(4096))])
        pack = self.out / manifest["pack"]
        data = bytearray(pack.read_bytes())
        data[len(data) // 2] ^= 0xFF
        pack.write_bytes(bytes(data))
        with self.assertRaises(RuntimeError):
            vf.check_pack(pack, manifest, self.gpg)

    def test_check_pack_detects_a_manifest_that_does_not_match_the_contents(self):
        manifest, _ = self.seal([self.write("Pic/2025-05/a.jpg", b"x")])
        manifest["files"][0]["sha256"] = "0" * 64
        with self.assertRaises(RuntimeError):
            vf.check_pack(self.out / manifest["pack"], manifest, self.gpg)

    def test_changed_and_missing_files_are_left_for_the_next_run(self):
        kept = self.write("Pic/2025-05/kept.jpg", b"k")
        changed_rel, changed_sig = self.write("Pic/2025-05/changed.jpg", b"c")
        missing = self.write("Pic/2025-05/missing.jpg", b"m")
        (self.source / changed_rel).write_bytes(b"changed afterwards")
        (self.source / missing[0]).unlink()
        manifest, _ = self.seal([kept, (changed_rel, changed_sig), missing])
        self.assertEqual([f["path"] for f in manifest["files"]], ["nt_data/Pic/2025-05/kept.jpg"])
        vf.check_pack(self.out / manifest["pack"], manifest, self.gpg)

    def test_a_batch_with_nothing_left_produces_no_files(self):
        rel, s = self.write("Pic/2025-05/gone.jpg", b"g")
        (self.source / rel).unlink()
        self.assertEqual(self.seal([(rel, s)]), (None, 0))
        self.assertEqual(list(self.out.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
