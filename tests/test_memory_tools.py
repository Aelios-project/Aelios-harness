"""Native memory settings and the coding model's world-book tools."""
from __future__ import annotations

import json

import pytest

from fakes import FakeResponses, make_session, say
from freehand import session
from freehand.runtime import memory
from freehand.runtime.agent import Agent, tool_specs


def test_memory_defaults_are_opt_in_for_runtime_and_enabled_for_real_sessions(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("FREEHAND_HOME", str(home))
    assert memory.DEFAULTS["enabled"] is False
    assert memory.DEFAULTS["auto_archive"] is False and memory.DEFAULTS["auto_remember"] is False
    cfg = session.new_config(tmp_path, interactive=True)
    assert cfg["memory"] == {**memory.SESSION_DEFAULTS, "vault": str(home / "memory")}
    assert cfg["memory"]["context_budget"] == 6000
    assert cfg["memory"]["remember_every"] == 6 and cfg["memory"]["remember_idle_s"] == 180
    custom = session.new_config(tmp_path, interactive=True,
                                overrides={"memory": {"vault": str(tmp_path / "lite"), "auto_remember": False}})
    assert custom["memory"]["vault"] == str(tmp_path / "lite")
    assert custom["memory"]["enabled"] is True and custom["memory"]["auto_remember"] is False
    disabled = session.new_config(tmp_path, interactive=True, overrides={"memory": {"enabled": False}})
    assert disabled["memory"]["enabled"] is False
    assert [spec["name"] for spec in tool_specs("someone")] == ["bash"]
    assert [spec["name"] for spec in tool_specs("someone", harness_tools=True)] == [
        "bash", "job", "read_image", "edit"]
    assert [spec["name"] for spec in tool_specs("someone", harness_tools=True, memory_tools=True)] == [
        "bash", "job", "read_image", "edit", "list_entries", "recall", "get_entry", "search_chat", "get_chat",
        "write_entry", "edit_entry", "edit_core"]
    assert [spec["name"] for spec in memory.tool_specs()] == list(memory.TOOL_NAMES)


def test_actual_session_agent_exposes_memory_tools_and_native_calls(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("FREEHAND_HOME", str(home))
    vault = tmp_path / "vault"
    srv = FakeResponses([[say("ok")]])
    try:
        d = session.create(tmp_path / "work", interactive=True, overrides={
            "api_base": srv.url, "api_key_env": None, "project_scope": "project:demo",
            "memory": {"vault": str(vault), "auto_remember": False},
        })
        agent = Agent(d)
        agent.log_to_stderr = False
        agent.start()
        agent.credentials = lambda force_refresh=False: (None, "none")
        assert [spec["name"] for spec in agent.tools][-len(memory.TOOL_NAMES):] == list(memory.TOOL_NAMES)
        made = json.loads(agent.tool_memory("write_entry", {
            "name": "部署约定", "content": "使用 uv run pytest", "keywords": ["部署", "pytest"],
            "scope": "project:demo", "refs": ["file:pyproject.toml:1"],
        }))
        entry = made["data"]["entry"]
        assert entry["scope"] == "project:demo" and entry["refs"] == ["file:pyproject.toml:1"]
        assert entry["file"] == "entries/部署约定.md" and made["data"]["history_id"]
        assert (vault / "entries" / "部署约定.md").exists()
        store = agent.memory_store()
        assert store.entry_history(entry["id"])[0]["actor"] == "ai"
        listed = json.loads(agent.tool_memory("list_entries", {"scope": "project:demo"}))
        assert listed["data"]["total"] == 1 and listed["data"]["entries"][0]["id"] == entry["id"]
        full = json.loads(agent.tool_memory("get_entry", {"id": entry["id"]}))
        assert full["data"]["entry"]["content"] == "使用 uv run pytest"
        recalled = json.loads(agent.tool_memory("recall", {"query": "部署", "compact": True}))
        assert recalled["data"]["entries"][0]["preview"] == "使用 uv run pytest"
        edited = json.loads(agent.tool_memory("edit_entry", {
            "id": entry["id"], "content": "使用 uv run pytest -q", "priority": 10}))
        assert edited["data"]["entry"]["content"] == "使用 uv run pytest -q"
        core = json.loads(agent.tool_memory("edit_core", {"content": "# 长期偏好\n", "reason": "test"}))
        assert core["data"]["changed"] is True
        assert (vault / "core.md").read_text(encoding="utf-8") == "# 长期偏好\n"
        assert store.core_history()[0]["actor"] == "ai"
    finally:
        srv.close()


def test_write_entry_defaults_to_the_auto_created_folder_project(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path / "home"))
    work = tmp_path / "work"
    work.mkdir()
    directory = session.create(work, interactive=True, overrides={
        "memory": {"vault": str(tmp_path / "vault"), "auto_remember": False}})
    agent = Agent(directory)
    agent.log_to_stderr = False
    agent.start()
    scope = agent.cfg["project_scope"]
    assert scope.startswith("project:")
    assert agent.cfg["project_id"]
    made = json.loads(agent.tool_memory("write_entry", {"name": "Project default", "content": "here"}))
    assert made["data"]["entry"]["scope"] == scope


def test_scope_injection_is_single_stable_note_and_not_a_keyword_source(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("FREEHAND_HOME", str(home))
    vault = tmp_path / "vault"
    store = memory.MemoryStore(vault)
    store.edit_core(content="global core", actor="user")
    store.create_entry({"name": "global", "content": "always global", "constantActive": True,
                        "scope": "global"}, actor="user")
    store.create_entry({"name": "project", "content": "project only", "keywords": ["部署"],
                        "scope": "project:demo"}, actor="user")
    store.create_entry({"name": "other", "content": "other only", "constantActive": True,
                        "scope": "project:other"}, actor="user")
    store.close()
    srv = FakeResponses([[say("done")]])
    try:
        d = session.create(tmp_path / "work", interactive=True, overrides={
            "api_base": srv.url, "api_key_env": None, "project_scope": "project:demo",
            "memory": {"vault": str(vault), "auto_remember": False, "auto_archive": False},
        })
        agent = Agent(d)
        agent.log_to_stderr = False
        agent.start()
        agent.items = [agent.provider.user([{"type": "input_text", "text": "继续部署"}])]
        assert agent.refresh_memory_context() is True
        notes = [item for item in agent.items if "aelios-memory" in json.dumps(item)]
        assert len(notes) == 1
        note = notes[0]["content"][0]["text"]
        assert "global core" in note and "project only" in note and "other only" not in note
        before = json.dumps(agent.items)
        assert agent.refresh_memory_context() is False
        assert json.dumps(agent.items) == before

        store = memory.MemoryStore(vault)
        store.create_entry({"name": "new", "content": "newly relevant", "keywords": ["继续部署"],
                            "scope": "project:demo"}, actor="user")
        store.close()
        assert agent.refresh_memory_context() is True
        notes = [item for item in agent.items if "aelios-memory" in json.dumps(item)]
        assert len(notes) == 1 and "newly relevant" in notes[0]["content"][0]["text"]
        # The injected note is harness material, not a user/assistant archive source.
        assert all("aelios-memory" not in item["content"]
                   for item in memory.dehydrate_items(agent.items))
    finally:
        srv.close()


def test_global_scope_fallback_and_tools_are_absent_when_memory_is_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path / "home"))
    h = make_session(tmp_path, "http://127.0.0.1:1", harness_tools=True,
                     memory={"enabled": True, "vault": str(tmp_path / "v")})
    agent = Agent(h)
    agent.load_config()
    assert agent._memory_scope() == "global"
    assert [spec["name"] for spec in agent.tools][-len(memory.TOOL_NAMES):] == list(memory.TOOL_NAMES)
    h2 = make_session(tmp_path / "two", "http://127.0.0.1:1", harness_tools=True)
    plain = Agent(h2)
    plain.load_config()
    assert plain.memory_store() is None
    assert [spec["name"] for spec in plain.tools] == [
        "bash", "job", "read_image", "edit", "grep", "web_fetch", "web_search"]


def make_scoped_agent(tmp_path, monkeypatch, scope="project:demo"):
    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path / "home"))
    srv = FakeResponses([[say("ok")]])
    d = session.create(tmp_path / "work", interactive=True, overrides={
        "api_base": srv.url, "api_key_env": None, "project_scope": scope,
        "memory": {"vault": str(tmp_path / "vault"), "auto_remember": False},
    })
    agent = Agent(d)
    agent.log_to_stderr = False
    agent.start()
    agent.credentials = lambda force_refresh=False: (None, "none")
    return srv, agent


def test_native_recall_preview_and_archive_reference_chain(tmp_path, monkeypatch):
    srv, agent = make_scoped_agent(tmp_path, monkeypatch)
    try:
        quote = "我难过的时候，先听我说完，别急着给建议。"
        content = "今天的记录。" * 45 + quote
        messages = [{"role": "assistant", "content": "前一句"}, {"role": "user", "content": quote},
                    {"role": "assistant", "content": "后一句"}]
        store = agent.memory_store()
        ids = store.log_conversation(messages, conversation_id="first")["messageIds"]
        store.log_conversation(messages, conversation_id="second")
        ref = "chat:" + ids[1]

        def call(tool, **args):
            return json.loads(agent.tool_memory(tool, args))["data"]

        entry = call("write_entry", name="相处偏好", content=content, keywords=["安慰"], refs=[ref])["entry"]
        for query in ("先听我说完", "安慰 先听我说完"):
            result = call("recall", query=query, compact=True, preview_mode="match")["entries"][0]
            assert result["id"] == entry["id"] and result["refs"] == [ref]
            assert quote in result["preview"] and len(result["preview"]) == 160 and "content" not in result
        for query in ("安慰", "相处偏好"):
            result = call("recall", query=query, compact=True, preview_mode="match")["entries"][0]
            assert result["preview"] == content[:160]
        assert call("recall", query="先听我说完", compact=True)["entries"][0]["preview"] == content[:160]
        full = call("recall", query="安慰", preview_mode="match")["entries"][0]
        assert full["content"] == content and "preview" not in full
        with pytest.raises(ValueError, match="preview_mode"):
            call("recall", query="安慰", compact=True, preview_mode="invalid")

        reference, = call("get_entry", id=entry["id"])["entry"]["refs"]
        assert reference == ref
        archive = call("get_chat", message_id=reference, context_size=2)
        assert archive["message"]["id"] == ids[1] and archive["message"]["content"] == quote
        assert [message["id"] for message in archive["context"]] == ids
        assert [message.get("hit") for message in archive["context"]] == [None, True, None]
        target = call("get_chat", message_id=ids[1], context_size=0)
        assert target["context"] == [{**{k: v for k, v in archive["message"].items() if k != "content"}, "hit": True}]
        assert "content" not in archive["context"][1] and archive["context"][0]["content"] == "前一句"
        with pytest.raises(ValueError, match="Chat message not found"):
            call("get_chat", message_id="msg_" + "0" * 40)
        for reference in ("file:core.md", "https://example.test/chat"):
            with pytest.raises(ValueError, match="Invalid message_id"):
                call("get_chat", message_id=reference)
    finally:
        srv.close()


def test_model_tools_are_confined_to_the_session_scope(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    store = memory.MemoryStore(vault)
    store.create_entry({"name": "global", "content": "global rule", "scope": "global"}, actor="user")
    mine = store.create_entry({"name": "mine", "content": "my project rule", "scope": "project:demo"},
                              actor="user")
    other = store.create_entry({"name": "other", "content": "other secret", "keywords": ["needle"],
                                "scope": "project:other"}, actor="user")
    store.close()
    srv, agent = make_scoped_agent(tmp_path, monkeypatch)
    try:
        listed = json.loads(agent.tool_memory("list_entries", {}))
        names = {entry["name"] for entry in listed["data"]["entries"]}
        assert names == {"global", "mine"}
        with pytest.raises(ValueError, match="outside this session"):
            agent.tool_memory("list_entries", {"scope": "project:other"})
        with pytest.raises(ValueError, match="Entry not found"):
            agent.tool_memory("get_entry", {"id": other["id"]})
        with pytest.raises(ValueError, match="Entry not found"):
            agent.tool_memory("edit_entry", {"id": other["id"], "content": "hacked"})
        with pytest.raises(ValueError, match="outside this session"):
            agent.tool_memory("write_entry", {"name": "bad", "content": "x", "scope": "project:other"})
        with pytest.raises(ValueError, match="outside this session"):
            agent.tool_memory("edit_entry", {"id": mine["id"], "scope": "project:other"})
        made = json.loads(agent.tool_memory("write_entry", {"name": "new", "content": "x"}))
        assert made["data"]["entry"]["scope"] == "project:demo"
        recalled = json.loads(agent.tool_memory("recall", {"query": "needle"}))
        assert recalled["data"]["entries"] == []
        store = memory.MemoryStore(vault)
        assert store.get_entry(other["id"])["content"] == "other secret"
        store.close()
    finally:
        srv.close()


def test_global_session_memory_tools_stay_global(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    store = memory.MemoryStore(vault)
    store.create_entry({"name": "other", "content": "project secret", "scope": "project:other"},
                       actor="user")
    store.close()
    srv, agent = make_scoped_agent(tmp_path, monkeypatch, scope="global")
    try:
        assert json.loads(agent.tool_memory("list_entries", {}))["data"]["entries"] == []
        with pytest.raises(ValueError, match="outside this session"):
            agent.tool_memory("list_entries", {"scope": "project:other"})
        made = json.loads(agent.tool_memory("write_entry", {"name": "global fact", "content": "x"}))
        assert made["data"]["entry"]["scope"] == "global"
    finally:
        srv.close()


def test_submit_injects_scope_filtered_memory_and_archives_only_the_visible_turn(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path / "home"))
    vault = tmp_path / "vault"
    store = memory.MemoryStore(vault)
    store.edit_core(content="visible-core-marker", actor="user")
    store.create_entry({"name": "project marker", "content": "project-entry-marker",
                        "keywords": ["部署"], "scope": "project:demo"}, actor="user")
    store.create_entry({"name": "other marker", "content": "other-entry-marker",
                        "constantActive": True, "scope": "project:other"}, actor="user")
    store.close()
    srv = FakeResponses([[say("visible-answer")]])
    try:
        d = session.create(tmp_path / "work", interactive=True, overrides={
            "api_base": srv.url, "api_key_env": None, "project_scope": "project:demo",
            "memory": {"vault": str(vault), "auto_archive": True, "auto_remember": False},
        })
        agent = Agent(d)
        agent.log_to_stderr = False
        agent.start()
        agent.credentials = lambda force_refresh=False: (None, "none")
        assert agent.submit("继续部署")[0] == "replied"
        payload = json.dumps(srv.requests[0]["input"], ensure_ascii=False)
        assert "visible-core-marker" in payload and "project-entry-marker" in payload
        assert "other-entry-marker" not in payload
        store = memory.MemoryStore(vault)
        rows = store.conn.execute("SELECT role, content FROM chat_messages ORDER BY position, id").fetchall()
        contents = [row["content"] for row in rows]
        assert any("继续部署" in content for content in contents)
        assert "visible-answer" in contents
        assert all("aelios-memory" not in content and "visible-core-marker" not in content
                   for content in contents)
        store.close()
    finally:
        srv.close()