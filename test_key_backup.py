import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import _testenv  # noqa: F401  (must precede project imports)
import recovery
import rotate


class KeyBackupTest(unittest.TestCase):
    def test_unattended_backup_retry_and_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            cloud = Path(tmp) / "cloud"
            cloud.mkdir()
            uploads = []
            fail_readback = True

            def drive(command, source, target):
                nonlocal fail_readback
                if command == "upload":
                    uploads.append((target, Path(source).read_bytes()))
                    shutil.copyfile(source, cloud / Path(target).name)
                elif command == "download":
                    if fail_readback:
                        fail_readback = False
                        raise RuntimeError("offline")
                    shutil.copy(cloud / Path(source).name, target)
                else:
                    self.fail(command)

            password = os.urandom(32).hex().encode()
            with patch.object(rotate, "STATE", state), patch.object(rotate, "drive", side_effect=drive), \
                    patch.object(recovery, "wrap_password", return_value=password):
                with patch("sys.argv", ["rotate.py", "init"]):
                    rotate.main()
                original = (state / "recovery.key").read_bytes()
                db = sqlite3.connect(":memory:")
                self.addCleanup(db.close)
                db.execute("CREATE TABLE meta(key PRIMARY KEY,value)")
                with self.assertRaisesRegex(RuntimeError, "offline"):
                    rotate.backup_key(db, "vault")
                self.assertIsNone(db.execute("SELECT value FROM meta").fetchone())
                rotate.backup_key(db, "vault")
                rotate.backup_key(db, "vault")
                self.assertEqual(len(set(uploads)), 1)
                name, ciphertext = uploads[0]
                self.assertEqual(db.execute("SELECT value FROM meta").fetchone()[0], name)
                self.assertNotIn(original.strip(), ciphertext)
                config_file = state / "config.json"
                config = json.loads(config_file.read_text())
                config["baidu_passphrase_escrow"] = True
                config_file.write_text(json.dumps(config))
                pass_name = Path(name).with_suffix(".passphrase").name

                def corrupted_readback(command, source, target):
                    drive(command, source, target)
                    if command == "download" and source.endswith(".passphrase"):
                        (Path(target) / pass_name).write_bytes(b"corrupted")

                with patch.object(rotate, "drive", side_effect=corrupted_readback):
                    with self.assertRaisesRegex(RuntimeError, "校验"):
                        rotate.backup_key(db, "vault")
                self.assertIsNone(db.execute("SELECT value FROM meta WHERE key='verified_passphrase_copy'").fetchone())
                rotate.backup_key(db, "vault")
                self.assertEqual(db.execute("SELECT value FROM meta WHERE key='verified_passphrase_copy'").fetchone()[0], "vault/" + pass_name)
                self.assertEqual({p.name for p in cloud.iterdir()}, {Path(name).name, pass_name})
                shutil.rmtree(state)
                home = Path(tmp) / "new-gpg-home"
                home.mkdir(mode=0o700)
                cmd = [rotate.GPG, "--homedir", home, "--batch", "--no-symkey-cache",
                       "--pinentry-mode", "loopback", "--passphrase-fd", "0", "--decrypt",
                       cloud / Path(name).name]
                self.assertNotEqual(subprocess.run(cmd, input=b"wrong\n", capture_output=True).returncode, 0)
                result = subprocess.run(cmd, input=(cloud / pass_name).read_bytes(), capture_output=True, check=True)
                self.assertEqual(result.stdout, original)

    def test_keychain_locked_does_not_generate_replacement(self):
        with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 36)) as run:
            with self.assertRaisesRegex(RuntimeError, "读取失败"):
                recovery.keychain_password("ab" * 8)
            run.assert_called_once()
