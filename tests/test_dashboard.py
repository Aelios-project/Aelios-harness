"""The web overview reads jobs, handoffs, memory passes and pictures from disk; it never shows a handoff letter."""
from __future__ import annotations

import json
import re
import struct
import subprocess
import time
import zlib
from pathlib import Path

from freehand import dashboard, session
from freehand.runtime import auth, jobs, media
import test_workbench as wb
from test_workbench import create, get, post

client = wb.client


def png(width=2, height=1):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    rows = b"".join(b"\x00" + b"\xff\x00\x00" * width for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def spoken(client):
    """A session the person has written in: the lists leave out one that was only opened."""
    sid = create(client)
    (session.sessions_dir() / sid / "messages.json").write_text(json.dumps([{"time": time.time(), "text": "hi"}]))
    return sid


def journal(sid, *records):
    folder = session.sessions_dir() / sid / "log"
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "journal.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": time.time(), "turn": 1, "kind": "tool", "name": "bash"}) + "\n")
        for rec in records:
            f.write(json.dumps({"ts": time.time(), "turn": 2, **rec}, ensure_ascii=False) + "\n")


def test_handoff_threshold_follows_the_window_and_is_absent_when_off():
    assert dashboard.handoff_at({"context_window": 200_000, "handoff": {"enabled": True}}) == 156_000
    assert dashboard.handoff_at({"context_window": 200_000,
                                 "handoff": {"enabled": True, "threshold_tokens": 100_000}}) == 100_000
    assert dashboard.handoff_at({"context_window": 200_000, "handoff": {"enabled": False}}) is None
    assert dashboard.handoff_at({"context_window": 200_000, "handoff": {"enabled": "yes"}}) is None


def test_overview_counts_today_without_creating_a_job_database(client):
    sid = spoken(client)
    assert "handoff_at" in client.hub.controller(sid).state()
    status, data = get(client, "overview")
    assert status == 200, data
    assert data["sessions"]["today"] >= 1 and data["current"]["id"] == sid
    assert data["jobs"] == {"items": [], "counts": {}, "running": 0, "failed": []}
    assert data["handoffs"]["items"] == [] and data["remember"]["last"] is None
    assert data["memory"]["auto_remember"] is True and data["memory"]["remember_every"] == 6
    assert not (auth.home() / "jobs.sqlite3").exists()


def test_overview_records_handoffs_and_memory_passes_but_never_the_letter(client):
    sid = spoken(client)
    letter = session.sessions_dir() / sid / "handoffs" / "handoff-1.md"
    letter.parent.mkdir(parents=True)
    letter.write_text("# Handoff letter\n\nSECRET-LETTER-BODY\n", encoding="utf-8")
    journal(sid,
            {"kind": "handoff", "tokens_before": 158_000, "estimated_tokens_after": 44_000, "reason": "threshold",
             "letter": str(letter), "archive": str(letter.with_suffix(".json"))},
            {"kind": "handoff_failed", "reason": "manual", "error": "there is no complete earlier turn to hand off"},
            {"kind": "memory_remember", "reason": "every", "status": "completed", "writes": 2, "text": "saved"})
    status, data = get(client, "overview")
    assert status == 200, data
    done, failed = sorted(data["handoffs"]["items"], key=lambda r: r["ok"], reverse=True)
    assert (done["before"], done["after"], done["manual"], done["session"]) == (158_000, 44_000, False, sid)
    assert failed["ok"] is False and failed["manual"] is True and "no complete" in failed["error"]
    assert data["handoffs"]["today"] == 1
    assert data["remember"]["last"]["writes"] == 2 and data["remember"]["today"] == 1
    text = json.dumps(data)
    assert "SECRET-LETTER-BODY" not in text and "handoff-1.md" not in text and "letter" not in text


def test_jobs_list_log_and_a_person_can_stop_one(client):
    sid = create(client)
    store = jobs.JobStore(auth.home())
    log = store.log_dir / "manual.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("x" * 40_000 + "\nlast line\n")
    sleeper = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        running = store.create_job(session_id=sid, command="sleep 30", cwd=str(client.hub.cwd), pid=sleeper.pid,
                                   pgid=sleeper.pid, start_identity=jobs.process_identity(sleeper.pid),
                                   timeout_s=10, log_path=log)
        done = subprocess.Popen(["true"])
        done.wait()
        failed = store.create_job(session_id=sid, command="pytest -q", cwd=str(client.hub.cwd), pid=done.pid,
                                  pgid=done.pid, start_identity=None, timeout_s=10)
        store.finish(failed["id"], 1)

        status, data = get(client, "jobs")
        assert status == 200, data
        rows = {row["id"]: row for row in data["items"]}
        assert rows[running["id"]]["status"] == "running" and rows[failed["id"]]["status"] == "failed"
        assert rows[failed["id"]]["exit_code"] == 1 and rows[failed["id"]]["title"] == ""
        assert get(client, "jobs", sid, only="session")[1]["items"]
        assert get(client, "jobs", "someone-else", only="session")[1]["items"] == []

        overview = get(client, "overview")[1]["jobs"]
        assert overview["running"] == 1 and [j["id"] for j in overview["failed"]] == [failed["id"]]

        status, data = get(client, "job-log", id=running["id"])
        assert status == 200 and data["cut"] is True and data["text"].endswith("last line\n")
        assert len(data["text"]) == 30_000
        assert get(client, "job-log", id="job_missing")[0] == 404

        status, data = post(client, "job-stop", id=running["id"])
        assert status == 200, data
        assert data["job"]["status"] in ("stopped", "unknown")
        sleeper.wait(timeout=5)
    finally:
        if sleeper.poll() is None:
            sleeper.kill()


def test_pictures_are_listed_and_served_as_images_only(client):
    meta = media.MediaStore(auth.home() / "media").put(png(), "screenshot.png")
    status, data = get(client, "pictures")
    assert status == 200, data
    assert data["count"] == 1 and data["items"][0]["key"] == meta["key"]
    assert (data["items"][0]["width"], data["items"][0]["height"], data["items"][0]["name"]) == (2, 1, "screenshot.png")
    headers, body = client.raw(f"/api/media/{meta['key']}")
    assert body == png() and headers["Content-Type"] == "image/png"
    assert "sandbox" in headers["Content-Security-Policy"]
    assert client.request("/api/media/" + "0" * 32)[0] == 404
    assert client.request("/api/media/not-a-key")[0] == 404
    assert client.request(f"/api/media/{meta['key']}", token=False)[0] == 403


def test_overview_pictures_are_fetched_with_the_auth_header_not_linked(client):
    # The page signs in with an Authorization header (#286), which <img src> and window.open cannot send, and
    # /api/media takes no ticket: the overview fetches the bytes and shows them from a blob: URL.
    source = (Path(__file__).resolve().parents[1] / "src/freehand/web/overview.js").read_text()
    assert not re.search(r"\.src\s*=\s*`/api/media", source)
    assert not re.search(r"window\.open\([^)]*/api/media", source)
    assert "fetchBlob(`/api/media/" in source and "URL.revokeObjectURL" in source
    meta = media.MediaStore(auth.home() / "media").put(png(), "shot.png")
    headers, body = client.raw(f"/api/media/{meta['key']}")     # what fetchBlob sends: the Authorization header
    assert body == png() and headers["Content-Type"] == "image/png"
    # Not opened up for the picture's sake: no header, or a session's asset ticket, is still refused.
    sid = create(client)
    status, data = client.request(f"/api/ticket?scope=/api/sessions/{sid}/")
    assert status == 200, data
    assert client.request(f"/api/media/{meta['key']}?ticket={data['ticket']}", token=False)[0] == 403
    assert client.request(f"/api/media/{meta['key']}", token=False)[0] == 403


def test_a_memory_pass_reaches_the_page_only_when_it_saved_something(client):
    controller = client.hub.controller(create(client))
    seen = []
    controller.emit = seen.append
    controller.observe("memory_remember", {"reason": "every", "status": "completed", "writes": 0, "text": "SKIP"})
    controller.observe("memory_remember", {"reason": "idle", "status": "completed", "writes": 2, "text": "saved"})
    assert seen == [{"type": "memory_remember", "writes": 2, "reason": "idle"}]


def test_the_conversation_shows_a_handoff_by_its_numbers_and_not_its_letter(client):
    from freehand import control
    sid = spoken(client)
    folder = session.sessions_dir() / sid
    config = json.loads((folder / "config.json").read_text())
    (folder / "config.json").write_text(json.dumps({**config, "context_window": 200_000}))
    letter = folder / "handoffs" / "handoff-1.md"
    letter.parent.mkdir(parents=True)
    letter.write_text("SECRET-LETTER-BODY\n", encoding="utf-8")
    journal(sid, {"kind": "handoff", "tokens_before": 158_000, "estimated_tokens_after": 44_000,
                  "reason": "threshold", "letter": str(letter), "archive": str(letter.with_suffix(".json"))},
            {"kind": "handoff_failed", "reason": "manual", "error": "nothing to hand off"})
    done, failed = [e for e in control.history(folder) if e["type"] == "handoff"]
    assert isinstance(done["handoff"].pop("at"), float)
    assert done["handoff"] == {"ok": True, "manual": False, "before": 158_000, "after": 44_000, "error": "",
                               "window": 200_000}
    assert failed["handoff"]["ok"] is False and failed["handoff"]["manual"] is True
    assert failed["handoff"]["error"] == "nothing to hand off"
    assert "handoff-1.md" not in json.dumps([done, failed]) and "SECRET" not in json.dumps([done, failed])
