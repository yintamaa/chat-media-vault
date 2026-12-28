import contextlib
import fcntl
import http.client
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import _testenv  # noqa: F401  (must precede project imports)
import dashboard
import status


def fixture(state, worker):
    db = sqlite3.connect(state / "index.sqlite")
    db.execute("CREATE TABLE files(path TEXT PRIMARY KEY,sig TEXT,sha TEXT,pack TEXT,digest TEXT)")
    db.execute("CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT)")
    db.executemany("INSERT INTO files VALUES(?,?,?,?,?)",
                   [(f"a/{i}", json.dumps([1, i, 1000, 0, 0]), "x", f"chat-{i % 2}", "d") for i in range(4)])
    db.execute("INSERT INTO meta VALUES('completed','1000')")
    db.commit()
    db.close()
    (state / "status.json").write_text(json.dumps(worker))
    (state / "config.json").write_text(json.dumps(dict(archive_id="ab" * 8, local_retention_days=None)))


@contextlib.contextmanager
def worker_lock(state):
    with (state / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def running(now):
    packs = [dict(name=f"chat-{i}", files=10, bytes=100_000_000, started_at=now - 400 + 100 * i,
                  finished_at=now - 300 + 100 * i, pack_seconds=5, upload_seconds=80, verify_seconds=15,
                  run_started_at=now - 500) for i in range(3)]
    return dict(state="running", phase="uploading", pid=os.getpid(), run_started_at=now - 500,
                scan=dict(at=now - 450, files=1000, bytes=2_000_000_000, pending_files=500, pending_bytes=1_000_000_000),
                run=dict(packs=3, files=30, bytes=300_000_000, deferred=0), recent_packs=packs,
                current=dict(name="chat-x", files=10, bytes=100_000_000))


class StatusTest(unittest.TestCase):
    def test_progress_speed_and_eta(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            now = time.time()
            fixture(state, running(now))
            with worker_lock(state):
                s = status.build(state)
            self.assertEqual(s["cloud"], dict(packs=2, files=4, bytes=4000))
            self.assertEqual(s["progress"]["remaining_bytes"], 700_000_000)
            self.assertEqual(s["progress"]["percent"], 65.0)
            # three 100 MB packs over 300 s of wall clock
            self.assertAlmostEqual(s["speed"]["bytes_per_second"], 1_000_000)
            self.assertAlmostEqual(s["speed"]["eta_seconds"], 700)
            self.assertEqual(s["schedule"]["next_due_at"], 1000 + 7 * 86400)
            self.assertEqual(s["worker"]["phase_label"], "上传")
            self.assertNotIn("recovery", json.dumps(s))

    def test_resumed_pack_is_not_counted_twice(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            worker = running(time.time())
            # 100 MB finished from an interrupted run before the scan, then 200 MB after it.
            worker["scan"].update(run_files=10, run_bytes=100_000_000)
            fixture(state, worker)
            with worker_lock(state):
                s = status.build(state)
            self.assertEqual(s["progress"]["remaining_bytes"], 800_000_000)

    def test_speed_ignores_previous_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            worker = running(time.time())
            worker["run_started_at"] += 1
            fixture(state, worker)
            with worker_lock(state):
                s = status.build(state)
            self.assertEqual(s["speed"], dict(bytes_per_second=None, eta_seconds=None, window_packs=0))

    def test_resumed_pack_speed_ignores_downtime(self):
        now = time.time()
        pack = dict(bytes=60_000_000, started_at=now - 86400, finished_at=now, run_started_at=now - 60)
        rate, samples = status.speed([pack], now - 60)
        self.assertEqual((round(rate), samples), (1_000_000, 1))

    def test_paths_are_redacted_and_media_table_may_be_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            db = sqlite3.connect(state / "index.sqlite")
            db.execute("CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT)")
            db.commit()
            db.close()
            secret = "/Users/a/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files/wxid_secret/msg/file"
            (state / "status.json").write_text(json.dumps(dict(state="failed", error=dict(at=1, message=f"系统拒绝访问 {secret}。请检查"))))
            (state / "error.log").write_text("x" * 20000 + f"\n2026-11-29 02:46:44 [Errno 13] Permission denied: '{secret}'\n"
                                             "Traceback (most recent call last):\n  File \"/x.py\", line 1\nKeyboardInterrupt\n")
            s = status.build(state)
            text = json.dumps(s, ensure_ascii=False)
            self.assertNotIn("wxid_secret", text)
            self.assertIn("请检查", s["error"]["message"])
            self.assertEqual(s["error_log"], ["2026-11-29 02:46:44 [Errno 13] Permission denied: '‹路径›'"])
            self.assertEqual(s["cloud"], dict(packs=0, files=0, bytes=0))

    def test_dead_worker_is_reported_as_interrupted(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            fixture(state, running(time.time()))
            s = status.build(state)
            self.assertEqual(s["worker"]["state"], "interrupted")
            self.assertIsNone(s["speed"]["eta_seconds"])
            self.assertIsNone(s["current"])

    def test_never_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            s = status.build(Path(tmp))
            self.assertEqual(s["worker"]["state"], "never")
            self.assertIsNone(s["progress"])


class DashboardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name)
        fixture(self.state, running(time.time()))
        (self.state / "service-label").write_text("io.example.cmv\n")
        self.server = dashboard.make_server(self.state, 0)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.token = (self.state / "dashboard-token").read_text().strip()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def request(self, method, path, host=None, headers=None, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.putrequest(method, path, skip_host=True)
        conn.putheader("Host", host or f"127.0.0.1:{self.port}")
        for k, v in (headers or {}).items():
            conn.putheader(k, v)
        if body is not None:
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body)
        res = conn.getresponse()
        body = res.read()
        conn.close()
        return res.status, body

    def test_status_api_and_page(self):
        code, body = self.request("GET", "/api/status")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["schema"], 1)
        code, body = self.request("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn(b"/api/status", body)
        # Other local accounts can load the page, so it must not carry the control token.
        self.assertNotIn(self.token.encode(), body)
        code, _ = self.request("GET", "/api/status", host=f"localhost:{self.port}")
        self.assertEqual(code, 200)

    def test_foreign_host_is_rejected(self):
        code, _ = self.request("GET", "/api/status", host="attacker.example:80")
        self.assertEqual(code, 403)
        code, body = self.request("GET", "/", host=f"evil.example:{self.port}")
        self.assertEqual(code, 403)
        self.assertNotIn(self.token.encode(), body)

    def test_settings_switch(self):
        auth = {"Authorization": "Bearer " + self.token, "Content-Type": "application/json"}
        config = self.state / "config.json"
        before = json.loads(config.read_text())
        code, _ = self.request("POST", "/api/settings", body=b'{"concurrent_verify": true}')
        self.assertEqual(code, 401)
        for bad in (b'{"concurrent_verify": "yes"}', b'{"local_retention_days": 7}', b'[]', b'{}', b'not json'):
            code, _ = self.request("POST", "/api/settings", headers=auth, body=bad)
            self.assertEqual(code, 400, bad)
        self.assertEqual(json.loads(config.read_text()), before)
        code, body = self.request("POST", "/api/settings", headers=auth, body=b'{"concurrent_verify": true}')
        self.assertEqual((code, json.loads(body)), (200, {"concurrent_verify": True}))
        saved = json.loads(config.read_text())
        self.assertEqual(saved, dict(before, concurrent_verify=True))
        self.assertEqual(oct(config.stat().st_mode & 0o777), "0o600")
        code, body = self.request("GET", "/api/status")
        self.assertTrue(json.loads(body)["settings"]["concurrent_verify"])

    def test_settings_save_keeps_a_concurrent_manual_edit(self):
        config = self.state / "config.json"
        real_fsync = os.fsync
        edited = []

        def edit_during_save(fd):
            real_fsync(fd)
            if not edited:
                edited.append(True)
                manual = json.loads(config.read_text())
                config.write_text(json.dumps(dict(manual, local_retention_days=90)))

        with patch("os.fsync", side_effect=edit_during_save):
            saved = dashboard.update_config(self.state, {"concurrent_verify": True})
        self.assertEqual((saved["local_retention_days"], saved["concurrent_verify"]), (90, True))
        self.assertEqual(json.loads(config.read_text()), saved)

    def test_settings_reject_a_non_object_config(self):
        (self.state / "config.json").write_text("[]")
        auth = {"Authorization": "Bearer " + self.token}
        code, body = self.request("POST", "/api/settings", headers=auth, body=b'{"concurrent_verify": true}')
        self.assertEqual(code, 500)
        self.assertIn("JSON", json.loads(body)["error"])

    def test_invalid_token_file_is_rejected(self):
        (self.state / "dashboard-token").write_text("")
        with self.assertRaises(RuntimeError):
            dashboard.api_token(self.state)

    def test_run_requires_token(self):
        with patch.object(dashboard, "start_worker") as start:
            code, _ = self.request("POST", "/api/run")
            self.assertEqual(code, 401)
            code, _ = self.request("POST", "/api/run", headers={"Authorization": "Bearer wrong"})
            self.assertEqual(code, 401)
            start.assert_not_called()
            code, _ = self.request("POST", "/api/run", headers={"Authorization": "Bearer " + self.token})
            self.assertEqual(code, 202)
            start.assert_called_once()

    def test_access_retry_requires_authorization_and_a_successful_launch(self):
        paused = self.state / status.ACCESS_PAUSE
        paused.touch()
        retry = self.state / status.ACCESS_RETRY
        auth = {"Authorization": "Bearer " + self.token}
        with patch.object(dashboard.rotate, "WSL", False), patch.object(dashboard.subprocess, "run") as launch:
            self.assertEqual(self.request("POST", "/api/run")[0], 401)
            launch.assert_not_called()
            self.assertFalse(retry.exists())
            launch.side_effect = OSError("launch failed")
            self.assertEqual(self.request("POST", "/api/run", headers=auth)[0], 502)
            self.assertFalse(retry.exists())
            self.assertTrue(paused.exists())
            launch.side_effect = None
            self.assertEqual(self.request("POST", "/api/run", headers=auth)[0], 202)
            self.assertTrue(retry.exists())
            self.assertTrue(paused.exists())


if __name__ == "__main__":
    unittest.main()
