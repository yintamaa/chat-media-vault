import os
from pathlib import Path
import runpy
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import rotate


backup = runpy.run_path(str(Path(__file__).with_name("backup-key.command")))["backup"]


class KeyBackupTest(unittest.TestCase):
    def test_restore_from_cloud_copy_without_original_mac(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            state = root / "state"
            cloud = root / "cloud"
            cloud.mkdir()
            uploads = []

            def drive(command, *args):
                if command == "mkdir":
                    (cloud / args[0]).mkdir()
                elif command == "upload":
                    uploads.append(Path(args[0]).name)
                    shutil.copyfile(args[0], cloud / args[1])
                elif command == "download":
                    shutil.copy(cloud / args[0], args[1])
                elif command != "ls":
                    self.fail(command)

            with patch.object(rotate, "STATE", state), patch.object(rotate, "drive", side_effect=drive):
                with patch("sys.argv", ["rotate.py", "init"]):
                    rotate.main()
                key = (state / "recovery.key").read_bytes()
                with self.assertRaises(ValueError):
                    backup(" ")
                with self.assertRaises(ValueError):
                    backup(key.decode().strip())
                password = os.urandom(24).hex()
                path = cloud / backup(password)
                self.assertEqual(uploads, ["archive-id.txt", path.name])
                self.assertNotIn(key.strip(), path.read_bytes())
                shutil.rmtree(state)
                home = root / "new-gpg-home"
                home.mkdir(mode=0o700)
                decrypt = [rotate.GPG, "--homedir", home, "--batch", "--no-symkey-cache",
                           "--pinentry-mode", "loopback", "--passphrase-fd", "0", "--decrypt", path]
                self.assertNotEqual(subprocess.run(decrypt, input=b"wrong\n", capture_output=True).returncode, 0)
                restored = subprocess.run(decrypt, input=password.encode() + b"\n", capture_output=True, check=True)
                self.assertEqual(restored.stdout, key)
