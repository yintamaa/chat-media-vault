"""Summarise archive progress as JSON for the dashboard and other UIs.

The worker records its phase and per-pack timings in status.json. This module
combines that file with index.sqlite and the schedule metadata. The output
contains counts, sizes, timings and pack names only: no keys, passphrases or
attachment paths. File system paths in error messages are redacted.
"""
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
import time

import storage

SCHEMA = 1
ACCESS_PAUSE = "access-paused"
ACCESS_RETRY = "access-retry"
WEEK = 7 * 86400
SPEED_WINDOW = 10
PHASES = {
    "binding": "连接网盘",
    "key-backup": "备份恢复密钥",
    "checking-folders": "检查附件目录",
    "scanning": "扫描附件",
    "packing": "打包加密",
    "uploading": "上传",
    "verifying": "回读校验",
    "uploaded": "等待校验",
    "ready": "等待上传",
    "pruning": "清理本机原件",
    "done": "本轮完成",
}
LOG_TAIL = 16 * 1024
# The worker writes one "YYYY-MM-DD HH:MM:SS message" line per failure; skip traceback lines.
LOG_ENTRY = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} ")
# Error text can name chat-account folders; keep only the message around the path.
PATH = re.compile(r"(?:/Users|/home|/mnt|/private|/var|/tmp|/Volumes)/[^，。；：\n'\"“”]*")
_index_cache = {}


def redact(text):
    return PATH.sub("‹路径›", str(text))


def load_worker(state):
    try:
        return json.loads((state / "status.json").read_text())
    except (OSError, ValueError):
        return {}


def worker_running(state):
    """The worker holds an exclusive lock while it runs, which survives PID reuse after a crash."""
    try:
        with (state / "lock").open("rb") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(lock, fcntl.LOCK_UN)
            return False
    except FileNotFoundError:
        return False


def index_totals(state):
    """Cloud totals from index.sqlite, cached until the file changes."""
    path = storage.layout(state)[0] / "index.sqlite"
    try:
        st = path.stat()
    except FileNotFoundError:
        return dict(packs=0, files=0, bytes=0), None
    key = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
    if _index_cache.get("key") != key:
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        try:
            tables = {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            files = size = packs = 0
            # Once the v2 migration has started, totals and the schedule describe the v2 archive.
            v2 = "v2_files" in tables
            table = "v2_files" if v2 else "files"
            if table in tables:
                # One aggregate statement keeps the read lock short while the worker commits.
                # v2 pack names repeat across account folders, so a pack is counted by folder and name.
                pack = "folder || '/' || pack" if v2 else "pack"
                files, packs, size = db.execute(
                    f"SELECT count(*), count(DISTINCT {pack}), coalesce(sum(json_extract(sig, '$[2]')), 0) "
                    f"FROM {table}").fetchone()
            row = None
            if "meta" in tables:
                key_name = "completed_v2" if v2 else "completed"
                row = db.execute("SELECT value FROM meta WHERE key=?", (key_name,)).fetchone()
        finally:
            db.close()
        _index_cache.update(key=key, totals=dict(packs=packs, files=files, bytes=size),
                            completed=float(row[0]) if row else None)
    return _index_cache["totals"], _index_cache["completed"]


def speed(packs, run_started_at):
    """Wall-clock throughput over the latest packs of the given run, and the sample count.

    Stages of neighbouring packs overlap, so the rate comes from the spacing of finish
    times rather than from per-pack durations.
    """
    window = [p for p in packs if run_started_at and p.get("run_started_at") == run_started_at]
    window = window[-(SPEED_WINDOW + 1):]
    if len(window) >= 2:
        counted = window[1:]
        elapsed = window[-1].get("finished_at", 0) - window[0].get("finished_at", 0)
    elif window:
        counted = window
        # A pack resumed from an interrupted run started before this run; ignore the downtime.
        began = max(window[0].get("started_at") or 0, run_started_at)
        elapsed = window[0].get("finished_at", 0) - began
    else:
        return None, 0
    if elapsed <= 0:
        return None, 0
    return sum(p.get("bytes", 0) for p in counted) / elapsed, len(counted)


def error_lines(state, limit=5):
    try:
        with (state / "error.log").open("rb") as log:
            start = max(0, log.seek(0, os.SEEK_END) - LOG_TAIL)
            log.seek(start)
            lines = log.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return []
    if start:
        lines = lines[1:]  # the first line of a partial read may be cut
    return [redact(line) for line in lines if LOG_ENTRY.match(line)][-limit:]


def build(state, config=None):
    state = Path(state)
    worker = load_worker(state)
    if config is None:
        try:
            config = json.loads((state / "config.json").read_text())
        except (OSError, ValueError):
            config = {}
    paused = (state / ACCESS_PAUSE).exists()
    if paused:
        # Dashboard polling must not ask for access to the external index either.
        cloud, completed = dict(packs=None, files=None, bytes=None), None
    else:
        try:
            cloud, completed = index_totals(state)
        except storage.Unavailable as exc:
            cloud, completed = dict(packs=0, files=0, bytes=0), None
            worker = dict(worker, state="failed", phase=None, error=dict(at=time.time(), message=str(exc)))
    packs = worker.get("recent_packs") or []
    run = worker.get("run") or {}
    scan = worker.get("scan")

    state_name = worker.get("state") or "never"
    if state_name == "running" and not worker_running(state):
        state_name = "interrupted"

    progress = None
    if scan:
        done_files = run.get("files", 0) - scan.get("run_files", 0)
        done_bytes = run.get("bytes", 0) - scan.get("run_bytes", 0)
        remaining_files = max(scan["pending_files"] - done_files, 0)
        remaining_bytes = max(scan["pending_bytes"] - done_bytes, 0)
        total_bytes = scan["bytes"]
        progress = dict(
            total_files=scan["files"], total_bytes=total_bytes,
            done_files=scan["files"] - remaining_files, done_bytes=total_bytes - remaining_bytes,
            remaining_files=remaining_files, remaining_bytes=remaining_bytes,
            percent=round(100 * (1 - remaining_bytes / total_bytes), 2) if total_bytes else 100.0,
            scanned_at=scan["at"])

    rate, samples = speed(packs, worker.get("run_started_at"))
    eta = None
    if rate and progress and progress["remaining_bytes"] and state_name == "running":
        eta = progress["remaining_bytes"] / rate

    phase = worker.get("phase")
    current = worker.get("current") if state_name == "running" else None
    order = {"uploading": 0, "verifying": 1, "packing": 2, "uploaded": 3, "ready": 4}
    activities = sorted(((worker.get("activities") or {}).values() if state_name == "running" else []),
                        key=lambda a: (order.get(a.get("stage"), 99), a.get("stage_started_at", 0)))
    activities = [dict(a, stage_label=PHASES.get(a.get("stage"))) for a in activities]
    error = worker.get("error")
    if error:
        error = dict(error, message=redact(error.get("message", "")))
    return dict(
        schema=SCHEMA,
        generated_at=time.time(),
        worker=dict(state=state_name, phase=phase, phase_label=PHASES.get(phase),
                    phase_started_at=worker.get("phase_started_at"), pid=worker.get("pid"),
                    updated_at=worker.get("updated_at"), run_started_at=worker.get("run_started_at")),
        progress=progress,
        speed=dict(bytes_per_second=rate, eta_seconds=eta, window_packs=samples),
        current=current,
        activities=activities,
        run=run,
        cloud=cloud,
        recent_packs=packs,
        settings=dict(concurrent_verify=config.get("concurrent_verify") is True),
        schedule=dict(access_paused=paused, last_completed_at=completed,
                      next_due_at=completed + WEEK if completed else None,
                      local_retention_days=config.get("local_retention_days")),
        error=error,
        error_log=error_lines(state),
    )
