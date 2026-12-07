"""Headless sessions use the same project context and automatic memory lifecycle as interactive ones."""
from __future__ import annotations

import json

from fakes import FakeResponses, say
from freehand import cli, projects, session
from freehand.runtime import memory


def test_headless_run_injects_project_memory_archives_visible_turn_and_project_context(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    record = projects.create("Headless Project", repo, instructions="Use the headless rules.")
    projects.write_knowledge(record, "notes.md", "# Notes\nShared facts.")
    vault = tmp_path / "vault"
    store = memory.MemoryStore(vault)
    store.edit_core(content="headless-core-marker", actor="user")
    store.create_entry({"name": "Headless entry", "content": "headless-entry-marker",
                        "constantActive": True, "scope": record["scope"]}, actor="user")
    store.close()
    session.save_setting("memory", {"vault": str(vault), "auto_remember": False})
    srv = FakeResponses([[say("headless-done")]])
    session.save_setting("api_base", srv.url)
    session.set_trust(repo, True)
    monkeypatch.chdir(repo)
    sessions_root = session.sessions_dir()
    before = set(sessions_root.iterdir()) if sessions_root.is_dir() else set()
    try:
        assert cli.main(["-p", "solve headless"]) == 0
    finally:
        srv.close()

    created = [path for path in sessions_root.iterdir() if path not in before]
    assert len(created) == 1
    session_dir = created[0]
    cfg = json.loads((session_dir / "config.json").read_text(encoding="utf-8"))
    assert cfg["project_id"] == record["slug"]
    assert cfg["project_scope"] == record["scope"]
    payload = json.dumps(srv.requests[0]["input"], ensure_ascii=False)
    assert "headless-core-marker" in payload and "headless-entry-marker" in payload
    assert "<project_instructions" in payload and "Use the headless rules." in payload
    assert "project_knowledge" in payload and "notes.md" in payload

    store = memory.MemoryStore(vault)
    rows = store.conn.execute("SELECT role, content FROM chat_messages ORDER BY position, id").fetchall()
    contents = [row["content"] for row in rows]
    assert any("solve headless" in content for content in contents)
    assert "headless-done" in contents
    assert all("headless-core-marker" not in content for content in contents)
    store.close()