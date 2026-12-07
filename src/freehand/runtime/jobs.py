"""Persistent background jobs for bash commands that outlive their foreground wait.

Job state lives in $FREEHAND_HOME/jobs.sqlite3 and each command's output in $FREEHAND_HOME/jobs/<id>.log.
A live Agent owns a daemon waiter while it can. If that process disappears, a later reader reconciles the record with
the operating system: a live process is still running, while a vanished process with no observed exit is "unknown".

Standard library only, Python 3.9+. This module is copied into benchmark containers with the rest of runtime/.
"""
from __future__ import annotations

import contextlib
import os
import re
import signal
import sqlite3
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Iterator

RUNNING = "running"
STOPPING = "stopping"
COMPLETED = "completed"
FAILED = "failed"
STOPPED = "stopped"
UNKNOWN = "unknown"
TERMINAL = frozenset((COMPLETED, FAILED, STOPPED, UNKNOWN))
JOB_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")
DEFAULT_READ_BYTES = 30_000
MAX_READ_BYTES = 200_000
MAX_LIST = 100


class JobError(ValueError):
    """A job request cannot be served safely."""


def freehand_home() -> Path:
    return Path(os.environ.get("FREEHAND_HOME") or (Path.home() / ".freehand"))


def new_job_id() -> str:
    return "job_" + uuid.uuid4().hex[:20]


def _now() -> float:
    return time.time()


def identity_matches(stored: str | None, current: str | None) -> bool:
    """Whether *current* proves that the stored process start is still the same live process.

    A bare ``pid:`` fallback or a missing identity only proves that some process has that pid, not that it is the
    job's original process, so it is treated as unknown and never as ownership.  Two concrete start identities must
    agree exactly; a recycled pid with a different start time is not adopted.
    """
    if not stored or not current:
        return False
    if stored.startswith("pid:") or current.startswith("pid:"):
        return False
    return stored == current


def process_identity(pid: int) -> str | None:
    """A start-time-based identity for a live process, or None when it is gone.

    The identity guards against pid reuse when a harness process died before it could reap a job. Linux exposes the
    scheduler start tick directly; macOS uses ps(1). If neither is available, a live pid still counts as alive, without
    reuse protection.
    """
    if pid <= 0:
        return None
    stat = Path(f"/proc/{pid}/stat")
    try:
        raw = stat.read_text(encoding="ascii")
    except FileNotFoundError:
        if Path("/proc").is_dir():
            return None
    except OSError:
        pass
    else:
        try:
            fields = raw[raw.rindex(") ") + 2:].split()
            if fields[0] == "Z":
                return None
            return f"proc:{fields[19]}"
        except (IndexError, ValueError):
            return None
    try:
        done = subprocess.run(["ps", "-p", str(pid), "-o", "stat=", "-o", "lstart="],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=2, check=False)
    except (OSError, subprocess.SubprocessError):
        done = None
    if done is not None:
        if done.returncode != 0:
            return None
        parts = done.stdout.decode("utf-8", "replace").strip().split(None, 1)
        if not parts or parts[0].startswith("Z"):
            return None
        started = parts[1].strip() if len(parts) > 1 else ""
        return f"ps:{started}" if started else f"pid:{pid}"
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError):
        return None
    return f"pid:{pid}"


def share_output(source: Path, destination: Path) -> str:
    """Make *destination* another live name for *source*, so later appends remain visible through both paths."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(source, destination)
        return "hardlink"
    except OSError:
        pass
    try:
        os.symlink(source, destination)
        return "symlink"
    except OSError:
        # Last resort for filesystems without links. The monitor keeps appending to the source, so a snapshot is only
        # a degraded fallback; normal macOS/Linux homes use a hardlink.
        import shutil
        shutil.copyfile(source, destination)
        return "copy"


def _job_from_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


class JobStore:
    def __init__(self, home: Path | None = None, session_id: str | None = None) -> None:
        self.home = Path(home) if home is not None else None
        self.session_id = session_id

    @property
    def root(self) -> Path:
        return self.home if self.home is not None else freehand_home()

    @property
    def db_path(self) -> Path:
        return self.root / "jobs.sqlite3"

    @property
    def log_dir(self) -> Path:
        return self.root / "jobs"

    def _connect(self) -> sqlite3.Connection:
        self.root.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS jobs (
                   id TEXT PRIMARY KEY,
                   session_id TEXT NOT NULL,
                   command TEXT NOT NULL,
                   cwd TEXT NOT NULL,
                   pid INTEGER NOT NULL,
                   pgid INTEGER NOT NULL,
                   start_identity TEXT,
                   status TEXT NOT NULL,
                   created_at REAL NOT NULL,
                   started_at REAL NOT NULL,
                   updated_at REAL NOT NULL,
                   ended_at REAL,
                   exit_code INTEGER,
                   timeout_s INTEGER,
                   log_path TEXT NOT NULL
               )"""
        )
        conn.execute("CREATE INDEX IF NOT EXISTS jobs_session_created ON jobs(session_id, created_at DESC)")
        return conn

    @contextlib.contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def create_job(self, *, session_id: str, command: str, cwd: str, pid: int, pgid: int,
                   start_identity: str | None, timeout_s: int, log_path: Path | None = None) -> dict[str, Any]:
        job_id = new_job_id()
        stamp = _now()
        path = Path(log_path) if log_path is not None else self.log_dir / f"{job_id}.log"
        with self._write() as conn:
            conn.execute(
                """INSERT INTO jobs
                   (id, session_id, command, cwd, pid, pgid, start_identity, status, created_at, started_at,
                    updated_at, ended_at, exit_code, timeout_s, log_path)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?)""",
                (job_id, str(session_id), command, str(cwd), int(pid), int(pgid), start_identity, RUNNING,
                 stamp, stamp, stamp, int(timeout_s), str(path)),
            )
        return self.get(job_id, refresh=False) or {"id": job_id, "log_path": str(path), "status": RUNNING}

    def get(self, job_id: str, refresh: bool = True) -> dict[str, Any] | None:
        if not isinstance(job_id, str) or not JOB_ID.match(job_id.strip()):
            raise JobError("invalid job_id; use a job_id returned by bash or job list")
        job_id = job_id.strip()
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        job = _job_from_row(row)
        return self.refresh(job_id) if job is not None and refresh else job

    def require(self, job_id: str, refresh: bool = True) -> dict[str, Any]:
        job = self.get(job_id, refresh=refresh)
        if job is None:
            raise JobError(f"unknown job_id {job_id!r}; use action=list to see available jobs")
        return job

    def refresh(self, job_id: str) -> dict[str, Any]:
        job = self.get(job_id, refresh=False)
        if job is None:
            raise JobError(f"unknown job_id {job_id!r}; use action=list to see available jobs")
        if job["status"] == STOPPING:
            identity = process_identity(int(job["pid"]))
            if identity is not None:
                return job
            stamp = _now()
            with self._write() as conn:
                conn.execute(
                    """UPDATE jobs SET status = ?, updated_at = ?, ended_at = ?
                       WHERE id = ? AND status = ?""",
                    (STOPPED, stamp, stamp, job_id, STOPPING),
                )
            return self.get(job_id, refresh=False) or job
        if job["status"] != RUNNING:
            return job
        identity = process_identity(int(job["pid"]))
        stored = job.get("start_identity")
        if identity_matches(stored, identity):
            return job
        stamp = _now()
        with self._write() as conn:
            conn.execute(
                """UPDATE jobs SET status = ?, updated_at = ?, ended_at = ?
                   WHERE id = ? AND status = ?""",
                (UNKNOWN, stamp, stamp, job_id, RUNNING),
            )
        return self.get(job_id, refresh=False) or job

    def finish(self, job_id: str, exit_code: int | None) -> dict[str, Any] | None:
        """Record an exit observed here. A running/stale-unknown job completes; stop() owns its own state."""
        if exit_code is None:
            status = UNKNOWN
        else:
            status = COMPLETED if int(exit_code) == 0 else FAILED
        stamp = _now()
        with self._write() as conn:
            conn.execute(
                """UPDATE jobs SET status = ?, exit_code = ?, updated_at = ?, ended_at = ?
                   WHERE id = ? AND status IN (?, ?)""",
                (status, exit_code, stamp, stamp, job_id, RUNNING, UNKNOWN),
            )
        return self.get(job_id, refresh=False)

    def list(self, *, session_id: str | None = None, all_sessions: bool = False,
             limit: int = 20, refresh: bool = True) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit or 20), MAX_LIST))
        if session_id is None:
            session_id = self.session_id
        with contextlib.closing(self._connect()) as conn:
            if all_sessions or not session_id:
                rows = conn.execute(
                    "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
            else:
                rows = conn.execute(
                    """SELECT * FROM jobs WHERE session_id = ?
                       ORDER BY created_at DESC LIMIT ?""", (str(session_id), limit)).fetchall()
        jobs = [_job_from_row(row) for row in rows]
        found = [job for job in jobs if job is not None]
        return [self.refresh(job["id"]) for job in found] if refresh else found

    def read(self, job_id: str, offset: int = 0, limit: int = DEFAULT_READ_BYTES) -> dict[str, Any]:
        job = self.require(job_id, refresh=True)
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise JobError("offset/cursor must be a non-negative byte offset")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise JobError("limit must be a positive number of bytes")
        limit = min(limit, MAX_READ_BYTES)
        path = Path(str(job["log_path"]))
        try:
            size = path.stat().st_size
            with open(path, "rb") as f:
                f.seek(min(offset, size))
                raw = f.read(limit)
        except FileNotFoundError:
            size, raw = 0, b""
        next_offset = min(offset, size) + len(raw)
        return {
            "job": job,
            "offset": offset,
            "next_offset": next_offset,
            "next_cursor": next_offset,
            "size": size,
            "eof": next_offset >= size,
            "text": raw.decode("utf-8", errors="replace"),
        }

    def stop(self, job_id: str) -> dict[str, Any]:
        job = self.require(job_id, refresh=True)
        if job["status"] in TERMINAL:
            return job
        if job["status"] == STOPPING:
            return job
        identity = process_identity(int(job["pid"]))
        stored = job.get("start_identity")
        if not identity_matches(stored, identity):
            return self.refresh(job_id)
        with self._write() as conn:
            changed = conn.execute(
                "UPDATE jobs SET status = ?, updated_at = ? WHERE id = ? AND status = ?",
                (STOPPING, _now(), job_id, RUNNING),
            ).rowcount
        if not changed:
            return self.require(job_id, refresh=False)
        sig = getattr(signal, "SIGKILL", signal.SIGTERM)
        try:
            os.killpg(int(job["pgid"]), sig)
        except ProcessLookupError:
            pass
        except PermissionError:
            with self._write() as conn:
                conn.execute("UPDATE jobs SET status = ?, updated_at = ? WHERE id = ? AND status = ?",
                             (UNKNOWN, _now(), job_id, STOPPING))
            raise JobError(f"job {job_id} could not be stopped (permission denied)") from None
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if process_identity(int(job["pid"])) is None:
                break
            time.sleep(0.02)
        stamp = _now()
        still_alive = process_identity(int(job["pid"])) is not None
        status = UNKNOWN if still_alive else STOPPED
        with self._write() as conn:
            conn.execute(
                """UPDATE jobs SET status = ?, exit_code = ?, updated_at = ?, ended_at = ?
                   WHERE id = ? AND status = ?""",
                (status, None if still_alive else -int(sig), stamp, stamp, job_id, STOPPING),
            )
        return self.require(job_id, refresh=False)


def format_job(job: dict[str, Any]) -> str:
    return (f"job_id: {job.get('id')}\n"
            f"status: {job.get('status')}\n"
            f"pid: {job.get('pid')}\n"
            f"exit_code: {job.get('exit_code') if job.get('exit_code') is not None else '-'}\n"
            f"log: {job.get('log_path')}\n"
            f"command: {str(job.get('command') or '')[:500]}")


def format_list(jobs: list[dict[str, Any]]) -> str:
    if not jobs:
        return "job: no background jobs for this session"
    lines = [f"{len(jobs)} background job(s), newest first:"]
    for job in jobs:
        lines.append(
            f"{job.get('id')}  {job.get('status')}  "
            f"exit={job.get('exit_code') if job.get('exit_code') is not None else '-'}  "
            f"log={job.get('log_path')}  {str(job.get('command') or '')[:160]}"
        )
    return "\n".join(lines)


def format_read(result: dict[str, Any]) -> str:
    job = result["job"]
    text = result["text"]
    header = (f"job_id: {job.get('id')}\n"
              f"status: {job.get('status')}\n"
              f"exit_code: {job.get('exit_code') if job.get('exit_code') is not None else '-'}\n"
              f"offset: {result['offset']}\n"
              f"next_offset: {result['next_offset']}\n"
              f"next_cursor: {result['next_cursor']}\n"
              f"log: {job.get('log_path')}")
    return header + "\n" + (text if text else "[no new output]")


def format_stop(job: dict[str, Any]) -> str:
    return format_job(job)