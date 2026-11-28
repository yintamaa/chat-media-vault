import contextlib
import io
import os
from pathlib import Path
import tarfile
import tempfile
import time
import unittest
from unittest.mock import patch

import _testenv  # noqa: F401  (must precede project imports)
import install
import recovery
import restore
import rotate

WX = "xwechat_files/wxid_fixture/msg/file/2025-01/报告.pdf"
QQ = "Tencent Files/12345/nt_qq/nt_data/Pic/2025-01/Ori/photo.jpg"
MAC = "com.tencent.qq/Data/Library/Application Support/QQ/sample/nt_data/File/a.txt"


@contextlib.contextmanager
def windows_layout(tmp):
    folders = dict(wechat=tmp / "D/WeChatData", qq=tmp / "C/Documents", downloads=tmp / "C/Downloads")
    with patch.object(rotate, "WSL", True), patch.object(rotate, "PATTERNS", rotate.WINDOWS_PATTERNS), \
            patch.object(rotate, "windows_folders", return_value=folders):
        yield folders


def payload(folder, names):
    path = folder / "payload.tar.gz"
    with tarfile.open(path, "w:gz") as tar:
        for name in names:
            member = tarfile.TarInfo(name)
            member.size = 5
            tar.addfile(member, io.BytesIO(b"hello"))
    return path


class WindowsLayoutTest(unittest.TestCase):
    def test_each_app_is_scanned_from_its_own_folder(self):
        with tempfile.TemporaryDirectory() as tmp, windows_layout(Path(tmp).resolve()) as folders:
            for root, rel in ((folders["wechat"], WX), (folders["qq"], QQ)):
                (root / rel).parent.mkdir(parents=True)
                (root / rel).write_bytes(b"data")
            with patch.object(time, "time", return_value=time.time() + 30 * 86400):
                found = sorted(rel for rel, _ in rotate.candidates())
            self.assertEqual(found, sorted([WX, QQ]))
            self.assertEqual(rotate.locate(WX), folders["wechat"] / WX)
            self.assertEqual(rotate.locate(QQ), folders["qq"] / QQ)

    def test_original_restore_uses_app_folders_and_rejects_mac_layout(self):
        with tempfile.TemporaryDirectory() as tmp, windows_layout(Path(tmp).resolve()) as folders:
            work = Path(tmp)
            for root in (folders["wechat"], folders["qq"]):
                root.mkdir(parents=True)
            result = restore.extract(payload(work, (WX, QQ)), None, set(), rotate.PATTERNS)
            self.assertEqual(result["restored"], 2)
            self.assertEqual((folders["wechat"] / WX).read_bytes(), b"hello")
            self.assertEqual((folders["qq"] / QQ).read_bytes(), b"hello")
            with self.assertRaises(ValueError):
                restore.extract(payload(work, (MAC,)), None, set(), rotate.PATTERNS)
            elsewhere = work / "elsewhere"
            elsewhere.mkdir()
            self.assertEqual(restore.extract(payload(work, (MAC,)), elsewhere, set())["restored"], 1)

    def test_dpapi_passphrase_is_created_once(self):
        sealed = {}

        def fake(script, data):
            if script == recovery.PROTECT:
                sealed[b"blob"] = data
                return b"blob"
            return sealed[data]

        with tempfile.TemporaryDirectory() as tmp, patch.object(recovery, "powershell", side_effect=fake) as ps:
            state = Path(tmp)
            first = recovery.dpapi_password(state, "ab" * 8)
            second = recovery.dpapi_password(state, "ab" * 8)
            self.assertEqual(first, second)
            self.assertRegex(first, rb"^[0-9a-f]{64}$")
            self.assertEqual(sum(call.args[0] == recovery.PROTECT for call in ps.call_args_list), 1)
            self.assertNotIn(first, (state / f"passphrase-{'ab' * 8}.dpapi").read_bytes())

    def test_dpapi_failure_does_not_leave_a_passphrase(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch("subprocess.run", return_value=unittest.mock.Mock(returncode=1, stdout=b"")):
            with self.assertRaisesRegex(RuntimeError, "数据保护"):
                recovery.dpapi_password(Path(tmp), "ab" * 8)
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_task_command(self):
        runner = Path("/home/u/.local/share/ChatMediaArchive/run-scheduled.sh")
        self.assertEqual(install.task_command("Ubuntu", "alice", runner),
                         f"conhost.exe --headless wsl.exe -d Ubuntu -u alice --exec {runner}")
        with self.assertRaises(SystemExit):
            install.task_command("My Distro", "alice", runner)

    def test_show_passphrase_never_creates_one(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(recovery, "WSL", True), \
                patch.object(recovery, "powershell") as ps:
            with self.assertRaisesRegex(RuntimeError, "没有该归档"):
                recovery.show_password(Path(tmp), "ab" * 8)
            ps.assert_not_called()
        with patch("subprocess.run", return_value=unittest.mock.Mock(returncode=44)) as run:
            with self.assertRaisesRegex(RuntimeError, "没有该归档"):
                recovery.keychain_password("ab" * 8, create=False)
            run.assert_called_once()

    def test_locked_files_defer_completion(self):
        with tempfile.TemporaryDirectory() as tmp, windows_layout(Path(tmp).resolve()) as folders:
            state = Path(tmp) / "state"
            state.mkdir()
            (folders["wechat"] / WX).parent.mkdir(parents=True)
            (folders["wechat"] / WX).write_bytes(b"data")
            real_open = os.open

            def busy(path, *args, **kwargs):
                if str(path).endswith(".pdf"):
                    raise PermissionError("in use")
                return real_open(path, *args, **kwargs)

            with patch.object(rotate, "STATE", state), patch.object(time, "time", return_value=time.time() + 30 * 86400):
                with patch("sys.argv", ["rotate", "init"]):
                    rotate.main()
                batch = list(rotate.candidates())
                with patch("os.open", side_effect=busy):
                    self.assertEqual(rotate.pack(batch), (None, 1))
                self.assertEqual(rotate.queued(), [])


if __name__ == "__main__":
    unittest.main()
