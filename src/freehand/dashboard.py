"""What the web overview shows: today's sessions, background jobs, handoffs, memory passes and stored pictures.

Read-only aggregation over what the runtime already writes to disk ($FREEHAND_HOME/jobs.sqlite3, media/ and each
session's log/journal.jsonl). A handoff letter's text is never read or returned: the overview records when a handoff
happened and how much context it freed, and the letter itself stays between the model and its next self.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Iterable

from freehand import session, ui
from freehand.runtime import auth, handoff, memory
from freehand.runtime import jobs as jobs_store
from freehand.runtime import media as media_store

JOURNAL_SESSIONS = 40               # the most recently used sessions whose journals are read
JOURNAL_DAYS = 7
JOURNAL_MAX_BYTES = 8_000_000       # a journal past this is read from its last bytes only
MEDIA_LISTED = 24
JOBS_LISTED = 50
EVENT_KINDS = ("handoff", "handoff_failed", "memory_remember", "memory_remember_failed")


def day_start(now: float | None = None) -> float:
    t = time.localtime(time.time() if now is None else now)
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))


def read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def handoff_at(config: dict[str, Any]) -> int | None:
    """The context size at which this session writes its next handoff letter, or None when it will not."""
    try:
        opts = handoff.settings(config)
    except ValueError:
        return None
    return handoff.threshold(config, opts) if opts.get("enabled") else None


def journal_events(folder: Path, kinds: Iterable[str] = EVENT_KINDS) -> list[dict[str, Any]]:
    """The journal records of these kinds, oldest first. Lines are matched as text before they are parsed: a long
    session's journal is mostly tool calls the overview does not need."""
    path = folder / "log" / "journal.jsonl"
    try:
        with path.open("rb") as f:
            size = f.seek(0, 2)
            f.seek(max(0, size - JOURNAL_MAX_BYTES))
            raw = f.read()
    except OSError:
        return []
    wanted = set(kinds)
    needles = tuple(f'"kind": "{k}"'.encode() for k in wanted)
    out = []
    for line in raw.splitlines():
        if not any(n in line for n in needles):
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and rec.get("kind") in wanted:
            out.append(rec)
    return out


def handoff_row(rec: dict[str, Any], s: dict[str, Any], window: Any) -> dict[str, Any]:
    # letter and archive paths are left out on purpose: see the module docstring
    return {"at": rec.get("ts"), "session": s["id"], "title": s.get("title") or "",
            "ok": rec.get("kind") == "handoff", "reason": rec.get("reason") or "",
            "manual": rec.get("reason") == "manual",
            "before": rec.get("tokens_before"), "after": rec.get("estimated_tokens_after"),
            "window": window if isinstance(window, int) and window > 0 else None,
            "error": str(rec.get("error") or "")[:300] if rec.get("kind") == "handoff_failed" else ""}


def handoff_event(rec: dict[str, Any], kind: str, window: Any = None) -> dict[str, Any]:
    """A handoff as the conversation in the page shows it: how much context it freed, and not where the letter is."""
    failed = kind == "handoff_failed" or bool(rec.get("error"))
    brief = {"ok": not failed, "manual": rec.get("reason") == "manual", "at": rec.get("ts"),
             "before": rec.get("tokens_before"), "after": None if failed else rec.get("estimated_tokens_after"),
             "error": str(rec.get("error") or "")[:300] if failed else "",
             "window": window if isinstance(window, int) and window > 0 else None}
    return {"type": "handoff", "note": ui.handoff_note({k: v for k, v in rec.items() if k != "letter"}),
            "handoff": brief}


def remember_row(rec: dict[str, Any], s: dict[str, Any]) -> dict[str, Any]:
    return {"at": rec.get("ts"), "session": s["id"], "title": s.get("title") or "",
            "ok": rec.get("kind") == "memory_remember" and rec.get("status") not in ("cancelled", "error"),
            "reason": rec.get("reason") or "", "writes": int(rec.get("writes") or 0),
            "status": rec.get("status") or ("failed" if rec.get("kind") == "memory_remember_failed" else "")}


def job_row(job: dict[str, Any], titles: dict[str, str]) -> dict[str, Any]:
    return {"id": job["id"], "session": job.get("session_id") or "", "title": titles.get(job.get("session_id"), ""),
            "command": job.get("command") or "", "cwd": job.get("cwd") or "", "status": job.get("status") or "",
            "started": job.get("started_at"), "ended": job.get("ended_at"), "exit_code": job.get("exit_code")}


def job_store() -> jobs_store.JobStore:
    return jobs_store.JobStore(auth.home())


def jobs(session_id: str | None = None, limit: int = JOBS_LISTED,
         titles: dict[str, str] | None = None) -> list[dict[str, Any]]:
    store = job_store()
    if not store.db_path.is_file():           # nothing ever ran in the background: create no database to say so
        return []
    found = store.list(session_id=session_id, all_sessions=not session_id, limit=limit)
    if titles is None:
        titles = {s["id"]: s.get("title") or "" for s in session.all_sessions()}
    return [job_row(job, titles) for job in found]


def job_log(job_id: str, limit: int = 30_000) -> dict[str, Any]:
    """The last part of a job's output, and the job as it is now."""
    store = job_store()
    if not store.db_path.is_file():
        raise jobs_store.JobError(f"unknown job_id {job_id!r}")
    job = store.require(job_id)
    try:
        size = Path(str(job["log_path"])).stat().st_size
    except OSError:
        size = 0
    start = max(0, size - limit)
    read = store.read(job_id, offset=start, limit=limit)
    return {"job": job_row(read["job"], {}), "text": read["text"], "size": read["size"], "cut": start > 0}


def stop_job(job_id: str) -> dict[str, Any]:
    store = job_store()
    if not store.db_path.is_file():
        raise jobs_store.JobError(f"unknown job_id {job_id!r}")
    return job_row(store.stop(job_id), {})


def pictures(limit: int = MEDIA_LISTED) -> dict[str, Any]:
    """Pictures taken in, newest first. Originals stay on this machine; only a prepared copy ever went to a model."""
    root = auth.home() / "media"
    rows = []
    try:
        sidecars = [p for p in root.glob("*.json") if media_store.KEY_RE.fullmatch(p.stem)]
    except OSError:
        sidecars = []
    sidecars.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    for path in sidecars[:limit]:
        meta = read_json(path)
        if meta.get("key") != path.stem:
            continue
        rows.append({"key": path.stem, "name": str(meta.get("name") or ""), "mime": meta.get("mime_type") or "",
                     "width": meta.get("width"), "height": meta.get("height"), "bytes": meta.get("bytes"),
                     "at": path.stat().st_mtime})
    return {"items": rows, "count": len(sidecars), "max_edge": media_store.MAX_EDGE}


def picture(key: str) -> tuple[bytes, str]:
    data, meta = media_store.MediaStore(auth.home() / "media").get(key)
    return data, str(meta.get("mime_type") or "application/octet-stream")


def memory_summary(settings: dict[str, Any]) -> dict[str, Any]:
    opts = {**memory.session_defaults(auth.home()), **(settings.get("memory") or {})}
    vault = memory.vault_path({"memory": opts}, auth.home())
    try:
        entries = sum(1 for p in (vault / "entries").glob("*.md") if p.is_file())
    except OSError:
        entries = 0
    return {"enabled": opts.get("enabled") is not False, "auto_remember": opts.get("auto_remember") is True,
            "remember_every": opts.get("remember_every"), "remember_idle_s": opts.get("remember_idle_s"),
            "entries": entries, "core": (vault / "core.md").is_file()}


def current(hub: Any, rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The session at work now, else the one used last: its context and where its next handoff is due."""
    if not rows:
        return None
    busy = [s for s in rows if (c := hub.controllers.get(s["id"])) is not None and (c.busy or c.elsewhere)]
    s = busy[0] if busy else rows[0]
    c = hub.controllers.get(s["id"])
    if c is not None:
        config, meta = c.agent.cfg, c.agent.meta
    else:
        config, meta = read_json(s["path"] / "config.json"), s.get("meta") or {}
    folder = session.project_path(s)
    return {"id": s["id"], "title": s.get("title") or "", "busy": bool(busy),
            "project": Path(folder).name if folder else "", "model": config.get("model") or "",
            "steps": meta.get("model_calls", 0), "context_tokens": meta.get("last_context_tokens") or 0,
            "context_window": config.get("context_window"), "handoff_at": handoff_at(config)}


def overview(hub: Any, now: float | None = None) -> dict[str, Any]:
    now = time.time() if now is None else now
    today = day_start(now)
    rows = [s for s in hub.listed_sessions() if not s.get("archived")]
    titles = {s["id"]: s.get("title") or "" for s in rows}
    handoffs, remembers = [], []
    for s in [s for s in rows if s["updated"] >= now - JOURNAL_DAYS * 86400][:JOURNAL_SESSIONS]:
        window = read_json(s["path"] / "config.json").get("context_window")
        for rec in journal_events(s["path"]):
            if rec.get("kind", "").startswith("handoff"):
                handoffs.append(handoff_row(rec, s, window))
            else:
                remembers.append(remember_row(rec, s))
    handoffs.sort(key=lambda r: r["at"] or 0, reverse=True)
    remembers.sort(key=lambda r: r["at"] or 0, reverse=True)
    listed = jobs(titles=titles)
    counts: dict[str, int] = {}
    for job in listed:
        counts[job["status"]] = counts.get(job["status"], 0) + 1
    failed = [j for j in listed if j["status"] == jobs_store.FAILED and (j["ended"] or 0) >= now - 86400]
    try:
        settings = session.read_settings()
    except session.SettingsError:                # the settings page says what is wrong; the overview still shows
        settings = {}
    return {
        "now": now,
        "sessions": {"today": sum(1 for s in rows if s["updated"] >= today),
                     "latest": max((s["updated"] for s in rows), default=None)},
        "current": current(hub, rows),
        "jobs": {"items": listed[:8], "counts": counts, "running": counts.get(jobs_store.RUNNING, 0),
                 "failed": failed[:5]},
        "handoffs": {"items": handoffs[:8], "today": sum(1 for r in handoffs if r["ok"] and (r["at"] or 0) >= today)},
        "remember": {"last": remembers[0] if remembers else None,
                     "today": sum(1 for r in remembers if (r["at"] or 0) >= today)},
        "memory": memory_summary(settings),
        "pictures": pictures(8),
    }
