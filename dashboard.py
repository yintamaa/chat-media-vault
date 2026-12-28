#!/usr/bin/env python3
"""Serve the archive dashboard and a JSON status API on the local machine only."""
import argparse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
import webbrowser

import rotate
import status

HERE = Path(__file__).resolve().parent


TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


def api_token(state):
    """Shared secret for control requests, readable only by the owner in the state directory."""
    path = state / "dashboard-token"
    if not path.exists():
        fd, staged = tempfile.mkstemp(dir=state, prefix=".dashboard-token-")
        try:
            with os.fdopen(fd, "w") as out:
                out.write(secrets.token_urlsafe(32) + "\n")
            # link() publishes only a complete file and never replaces a token another launch wrote.
            try:
                os.link(staged, path)
            except FileExistsError:
                pass
        finally:
            os.unlink(staged)
    token = path.read_text().strip()
    if not TOKEN.fullmatch(token):
        raise RuntimeError(f"看板令牌文件无效，请删除后重新启动：{path}")
    return token


# Settings the dashboard may change, with their validators.
SETTINGS = {"concurrent_verify": lambda v: type(v) is bool}


def update_config(state, changes, attempts=3):
    """Apply validated settings to config.json atomically, keeping every other key.

    If the file changes while the new copy is written, for example by a manual edit,
    the update starts again from the newer content instead of overwriting it.
    """
    path = state / "config.json"
    for _ in range(attempts):
        original = path.read_bytes()
        config = json.loads(original)
        if not isinstance(config, dict):
            raise ValueError("config.json 应为 JSON 对象")
        config.update(changes)
        fd, staged = tempfile.mkstemp(dir=state, prefix=".config-")
        try:
            with os.fdopen(fd, "w") as out:
                json.dump(config, out, indent=2)
                out.flush()
                os.fsync(out.fileno())
            if path.read_bytes() != original:
                continue
            os.replace(staged, path)
            return config
        finally:
            if os.path.exists(staged):
                os.unlink(staged)
    raise ValueError("config.json 正在被修改，请稍后重试")


def start_worker(state):
    label = (state / "service-label").read_text().strip()
    if rotate.WSL:
        command = ["schtasks.exe", "/Run", "/TN", label]
    else:
        command = ["/bin/launchctl", "kickstart", f"gui/{os.getuid()}/{label}"]
    retry = not rotate.WSL and (state / status.ACCESS_PAUSE).exists()
    request = state / status.ACCESS_RETRY
    if retry:
        if status.worker_running(state):
            return
        request.touch(mode=0o600)
    try:
        subprocess.run(command, check=True, capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        if retry:
            request.unlink(missing_ok=True)
        raise


class Handler(BaseHTTPRequestHandler):
    server_version = "ChatMediaVault"
    state = rotate.STATE
    token = ""
    page = b""
    hosts = frozenset()

    def log_message(self, *args):
        pass

    def send(self, code, body, content_type="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def allowed_host(self):
        # Rejecting foreign Host headers stops DNS-rebinding pages from reading the API.
        if self.headers.get("Host", "") in self.hosts:
            return True
        self.send(HTTPStatus.FORBIDDEN, dict(error="forbidden host"))
        return False

    def do_GET(self):
        if not self.allowed_host():
            return
        path = self.path.split("?", 1)[0]
        if path == "/":
            self.send(HTTPStatus.OK, self.page, "text/html; charset=utf-8")
        elif path == "/api/status":
            try:
                self.send(HTTPStatus.OK, status.build(self.state))
            except Exception as exc:  # the dashboard must keep serving while the worker writes
                self.send(HTTPStatus.SERVICE_UNAVAILABLE, dict(error=str(exc)))
        else:
            self.send(HTTPStatus.NOT_FOUND, dict(error="not found"))

    def do_POST(self):
        if not self.allowed_host():
            return
        if self.path not in ("/api/run", "/api/settings"):
            self.send(HTTPStatus.NOT_FOUND, dict(error="not found"))
            return
        supplied = self.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        if not self.token or not secrets.compare_digest(supplied, self.token):
            self.send(HTTPStatus.UNAUTHORIZED, dict(error="invalid token"))
            return
        if self.path == "/api/settings":
            self.change_settings()
            return
        try:
            start_worker(self.state)
        except (OSError, subprocess.SubprocessError) as exc:
            self.send(HTTPStatus.BAD_GATEWAY, dict(error=f"未能启动归档任务：{exc}"))
            return
        self.send(HTTPStatus.ACCEPTED, dict(ok=True))

    def change_settings(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 4096:
                raise ValueError
            changes = json.loads(self.rfile.read(length))
            if not isinstance(changes, dict) or not changes or \
                    any(key not in SETTINGS or not SETTINGS[key](value) for key, value in changes.items()):
                raise ValueError
        except ValueError:
            self.send(HTTPStatus.BAD_REQUEST, dict(error="只能修改 concurrent_verify，取值为 true 或 false"))
            return
        try:
            config = update_config(self.state, changes)
        except (OSError, ValueError) as exc:
            self.send(HTTPStatus.INTERNAL_SERVER_ERROR, dict(error=f"未能保存设置：{exc}"))
            return
        self.send(HTTPStatus.OK, {key: config[key] for key in SETTINGS if key in config})


def make_server(state, port):
    # The page carries no secret: other accounts on the machine can reach loopback too.
    # The launcher hands the token to the owner's browser in the URL fragment, which is never sent.
    handler = type("BoundHandler", (Handler,), dict(
        state=state, token=api_token(state), page=(HERE / "dashboard.html").read_bytes()))
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    bound = server.server_address[1]
    handler.hosts = frozenset({f"127.0.0.1:{bound}", f"localhost:{bound}"})
    return server


def open_browser(url):
    if rotate.WSL:
        subprocess.run(["rundll32.exe", "url.dll,FileProtocolHandler", url], capture_output=True)
    else:
        webbrowser.open(url)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--open", action="store_true", help="启动后在浏览器中打开看板")
    args = parser.parse_args()
    os.umask(0o077)
    server = make_server(rotate.STATE, args.port)
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"看板地址：{url}\n状态接口：{url}api/status\n按 Ctrl+C 停止。", flush=True)
    if args.open:
        open_browser(url + "#token=" + server.RequestHandlerClass.token)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError) as exc:
        sys.exit(f"看板未能启动：{exc}")
