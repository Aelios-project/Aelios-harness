"""/remember and automatic memory use the isolated same-model sidechain."""
from __future__ import annotations

import copy
import json
import shutil
import threading
import time
from pathlib import Path

import pytest

from fakes import FakeResponses, call, say
from freehand import control, projects, session
from freehand.runtime import memory
from freehand.runtime.agent import Agent


def memory_overrides(tmp_path: Path, **memory_values):
    values = {"vault": str(tmp_path / "vault"), "auto_archive": False,
              "auto_remember": False, "remember_idle_s": 0}
    values.update(memory_values)
    return {"api_key_env": None, "project_scope": "project:demo", "memory": values}


def make_agent(tmp_path: Path, server: FakeResponses, **overrides) -> Agent:
    opts = memory_overrides(tmp_path)
    opts.update(overrides)
    d = session.create(tmp_path / "work", interactive=True, overrides={"api_base": server.url, **opts})
    agent = Agent(d)
    agent.log_to_stderr = False
    agent.start()
    agent.credentials = lambda force_refresh=False: (None, "none")
    return agent


def write_call(name="架构决定", content="使用 AGPL", scope="project:demo", refs=None, call_id="memory-1"):
    arguments = {"name": name, "content": content, "refs": refs or ["file:pyproject.toml:1"]}
    if scope is not None:
        arguments["scope"] = scope
    return {"type": "function_call", "id": f"fc_{call_id}", "call_id": call_id, "name": "write_entry",
            "arguments": json.dumps(arguments)}


def edit_core_call(call_id="memory-core"):
    return {"type": "function_call", "id": f"fc_{call_id}", "call_id": call_id, "name": "edit_core",
            "arguments": json.dumps({"content": "# Core\n\n长期偏好。\n", "reason": "remember"})}


def test_manual_remember_uses_same_prefix_memory_only_tools_and_leaves_transcript(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path / "home"))
    store = memory.MemoryStore(tmp_path / "vault")
    store.create_entry({"name": "已有条目", "content": "旧内容", "scope": "project:demo", "keywords": ["架构"]},
                       actor="user")
    store.close()
    server = FakeResponses([[write_call(), edit_core_call()], [say("记下了")]])
    try:
        agent = make_agent(tmp_path, server)
        agent.items = [
            agent.provider.user([{"type": "input_text", "text": "我们决定使用 AGPL"}]),
            {"type": "message", "role": "assistant",
             "content": [{"type": "output_text", "text": "我会记住。"}]},
        ]
        agent.save_transcript()
        before = copy.deepcopy(agent.items)
        result = agent.remember(manual=True)
        assert result.ok and result.text == "记下了"
        assert agent.items == before
        assert agent._memory_last_writes == 2
        request = server.requests[0]
        assert request["input"][:-1] == before
        assert "Lightweight world-book directory" in request["input"][-1]["content"][0]["text"]
        assert "SKIP" in request["input"][-1]["content"][0]["text"]
        assert [tool["name"] for tool in request["tools"]] == [
            "list_entries", "get_entry", "write_entry", "edit_entry", "edit_core"]
        assert "bash" not in json.dumps(request["tools"]) and "read_image" not in json.dumps(request["tools"])
        entries = agent.memory_store().list_entries(scope="*", include_disabled=True)["entries"]
        made = next(entry for entry in entries if entry["name"] == "架构决定")
        assert made["scope"] == "project:demo" and made["refs"] == ["file:pyproject.toml:1"]
        assert (tmp_path / "vault" / "entries" / "架构决定.md").exists()
        history = agent.memory_store().entry_history(made["id"])
        assert history[0]["actor"] == "ai" and history[0]["action"] == "create"
        assert (tmp_path / "vault" / "core.md").read_text(encoding="utf-8") == "# Core\n\n长期偏好。\n"
        assert agent.memory_store().core_history()[0]["actor"] == "ai"
        # The sidechain used the same model and left no auxiliary prompt/reply in the transcript.
        assert "Lightweight world-book directory" not in json.dumps(agent.items)
        assert "记下了" not in json.dumps(agent.items)
    finally:
        server.close()


def test_failed_sidechain_rolls_back_memory_writes_and_auxiliary_turns(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path / "home"))
    server = FakeResponses([])
    try:
        agent = make_agent(tmp_path, server)
        agent.items = [agent.provider.user([{"type": "input_text", "text": "remember this"}])]
        agent.save_transcript()
        before = copy.deepcopy(agent.items)
        replies = [
            {"status": "completed", "output": [write_call()],
             "usage": {"input_tokens": 1, "output_tokens": 1}},
            {"status": "incomplete", "output": [say("cut off")],
             "usage": {"input_tokens": 1, "output_tokens": 1}},
        ]
        agent.call_model = lambda: replies.pop(0)
        result = agent.remember(manual=True)
        assert not result.ok and result.status == "incomplete"
        assert agent.items == before
        store = agent.memory_store()
        assert store.list_entries(scope="*", include_disabled=True)["total"] == 0
        assert not list((tmp_path / "vault" / "entries").glob("*.md"))
        assert store.entry_history  # API remains available after rollback
        journal = (agent.log_dir / "journal.jsonl").read_text(encoding="utf-8")
        assert "memory_remember_failed" in journal and "rolled_back" in journal
        assert "remember this" in json.dumps(before)
    finally:
        server.close()


def test_sidechain_failure_and_concurrency_leave_main_transcript_unchanged(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path / "home"))
    server = FakeResponses([])
    try:
        agent = make_agent(tmp_path, server)
        agent.items = [agent.provider.user([{"type": "input_text", "text": "original"}])]
        before = copy.deepcopy(agent.items)

        def boom(*args, **kwargs):
            raise RuntimeError("sidechain broke")

        from freehand.runtime import sidechain
        sidechain_run = sidechain.run
        monkeypatch.setattr(sidechain, "run", boom)
        result = agent.remember(manual=True)
        assert result.status == "error" and "sidechain broke" in result.error
        assert agent.items == before and not agent._sidechain_active
        monkeypatch.setattr(sidechain, "run", sidechain_run)
        agent._memory_turn_active = True
        assert agent.remember(manual=False).status == "busy"
        with pytest.raises(RuntimeError, match="wait for the current turn"):
            agent.remember(manual=True)
        assert agent.items == before
    finally:
        server.close()


def test_automatic_every_n_completed_turns_uses_the_same_sidechain(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path / "home"))
    server = FakeResponses([
        [say("one")],
        [say("two")],
        [write_call(name="每两轮", content="自动记下")],
        [say("SKIP")],
        [say("three")],
    ])
    try:
        agent = make_agent(tmp_path, server, memory={"auto_remember": True, "remember_every": 2,
                                                     "remember_idle_s": 0, "auto_archive": True})
        timers = []
        agent.memory_timer_factory = collect_timers(timers)
        assert agent.submit("first")[0] == "replied"
        assert len(server.requests) == 1
        assert agent.submit("second")[0] == "replied"
        # The every-N pass is off the completed turn's critical path: it runs from the background timer.
        assert len(server.requests) == 2
        assert agent._memory_every_pending and len(timers) == 1 and timers[0].delay == 1.0
        timers[0].callback()
        assert len(server.requests) == 4
        entries = agent.memory_store().list_entries(scope="*")["entries"]
        assert [entry["name"] for entry in entries] == ["每两轮"]
        assert "Lightweight world-book directory" in json.dumps(server.requests[2]["input"][-1])
        assert agent.submit("third")[0] == "replied"
        assert len(server.requests) == 5  # the next turn does not trigger another remember
    finally:
        server.close()


class FakeTimer:
    def __init__(self, delay, callback):
        self.delay, self.callback = delay, callback
        self.cancelled = False
        self.started = False
        self.daemon = False

    def start(self):
        self.started = True

    def cancel(self):
        self.cancelled = True


def collect_timers(timers):
    def factory(delay, callback):
        timer = FakeTimer(delay, callback)
        timers.append(timer)
        return timer
    return factory


def test_idle_timer_reschedules_around_turns_and_never_runs_during_active_turn(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path / "home"))
    server = FakeResponses([[say("one")], [say("two")]])
    try:
        agent = make_agent(tmp_path, server, memory={"auto_remember": True, "remember_every": 0,
                                                     "remember_idle_s": 180, "auto_archive": False})
        timers = []

        def factory(delay, callback):
            timer = FakeTimer(delay, callback)
            timers.append(timer)
            return timer

        agent.memory_timer_factory = factory
        agent.submit("first")
        assert len(timers) == 1 and timers[0].delay == 180 and timers[0].started
        agent.submit("second")
        assert timers[0].cancelled and len(timers) == 2
        calls = []
        agent.remember = lambda manual=True, reason="manual": calls.append(reason)
        agent._memory_turn_active = True
        agent._idle_remember()
        assert calls == []
        agent._memory_turn_active = False
        agent._idle_remember()
        assert calls == ["idle"]
        agent.schedule_auto_remember()
        agent.cancel_idle_remember()
        assert timers[-1].cancelled
    finally:
        server.close()


def test_agent_close_cancels_idle_timers_and_ignores_callbacks_already_queued(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path / "home"))
    server = FakeResponses([])
    try:
        agent = make_agent(tmp_path, server, memory={"auto_remember": True, "remember_every": 0,
                                                     "remember_idle_s": 180, "auto_archive": False})
        timers = []
        agent.memory_timer_factory = collect_timers(timers)
        agent._memory_has_activity = True
        first = agent.schedule_auto_remember()
        second = agent.schedule_auto_remember()
        assert first.cancelled and agent._memory_idle_timer is second
        calls = []
        agent.remember = lambda manual=True, reason="manual": calls.append(reason)

        first.callback()                         # already queued when cancel() ran: must not clear or run the new timer
        assert calls == [] and agent._memory_idle_timer is second
        agent.close()
        assert agent.closed and second.cancelled and agent._memory_idle_timer is None
        second.callback()                        # the same race after close
        assert calls == []
        assert agent.schedule_auto_remember() is None
        assert agent.schedule_auto_remember(delay=1) is None
        assert len(timers) == 2
    finally:
        server.close()


def test_idle_timer_is_safe_after_its_session_directory_disappears(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path / "home"))
    server = FakeResponses([])
    try:
        agent = make_agent(tmp_path, server, memory={"auto_remember": True, "remember_every": 0,
                                                     "remember_idle_s": 180, "auto_archive": False})
        timers = []
        agent.memory_timer_factory = collect_timers(timers)
        agent._memory_has_activity = True
        timer = agent.schedule_auto_remember()
        calls = []
        agent.remember = lambda manual=True, reason="manual": calls.append(reason)
        shutil.rmtree(agent.h)
        agent._idle_remember()                   # the direct path must not try to journal into a missing directory
        timer.callback()                         # nor may the timer callback leak an unhandled exception
        agent.log("session is gone")
        assert calls == [] and agent._memory_auto_running is False
    finally:
        server.close()


def test_server_close_and_session_delete_cancel_idle_timers(tmp_path, monkeypatch):
    from freehand import server

    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path / "home"))
    (tmp_path / "work").mkdir()
    httpd, hub = server.make_server(tmp_path / "work", 0)
    try:
        made = session.create(tmp_path / "work", interactive=True)
        ctrl = hub.controller(made.name)
        timers = []
        ctrl.agent.memory_timer_factory = collect_timers(timers)
        ctrl.agent.cfg["memory"].update({"enabled": True, "auto_remember": True, "remember_idle_s": 180})
        ctrl.agent._memory_has_activity = True
        timer = ctrl.agent.schedule_auto_remember()
        assert timer.started and not ctrl.closed and not ctrl.agent.closed

        httpd.server_close()
        assert ctrl.closed and ctrl.agent.closed
        assert timer.cancelled and ctrl.agent._memory_idle_timer is None

        other = session.create(tmp_path / "work", interactive=True)
        removed = hub.controller(other.name)
        removed.agent.memory_timer_factory = collect_timers(timers)
        removed.agent.cfg["memory"].update({"enabled": True, "auto_remember": True, "remember_idle_s": 180})
        removed.agent._memory_has_activity = True
        deleted_timer = removed.agent.schedule_auto_remember()
        hub.remove(other.name)
        assert removed.closed and removed.agent.closed and deleted_timer.cancelled
        assert not other.exists()
    finally:
        httpd.server_close()


def test_manual_tui_and_web_remember_commands_do_not_submit_a_message(tmp_path, monkeypatch):
    from freehand import server, ui
    from test_server import Client

    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path / "home"))
    assert "/remember" in ui.COMMANDS
    app = object.__new__(ui.Interactive)
    app.agent = type("A", (), {"remember": lambda self, manual=True: type("R", (), {
        "ok": True, "text": "SKIP", "error": ""})(), "_memory_last_writes": 0,
        "reset_cancel": lambda self: None})()
    app.wait = lambda label, work: (True, work())
    app.say = lambda *args, **kwargs: None
    app.refresh = lambda: None
    app.command("/remember")

    write = write_call(name="Web 记忆", content="来自 web", scope=None)
    server_fake = FakeResponses([[write], [say("SKIP")]])
    client = Client(tmp_path)
    try:
        session.save_setting("api_base", server_fake.url)
        session.set_trust(tmp_path, True)
        record = projects.create("Web remember", tmp_path)
        status, made = client.request("/api/sessions", {})
        assert status == 200
        ctrl = client.hub.controller(made["id"])
        ctrl.agent.cfg["memory"]["vault"] = str(tmp_path / "web-vault")
        ctrl.agent.cfg["memory"]["auto_remember"] = False
        ctrl.agent._memory_store_instance = None
        assert ctrl.agent.cfg["project_id"] == record["slug"]
        assert ctrl.agent.cfg["project_scope"] == record["scope"]
        before = copy.deepcopy(ctrl.agent.items)
        status, data = client.request(f"/api/sessions/{made['id']}/remember", {})
        assert status == 200 and data["result"] is True and data["writes"] == 1
        assert ctrl.agent.items == before
        assert (tmp_path / "web-vault" / "entries" / "Web 记忆.md").exists()
        entries = ctrl.agent.memory_store().list_entries(
            scope=record["scope"], scope_only=True, include_disabled=True)["entries"]
        assert [entry["name"] for entry in entries] == ["Web 记忆"]
        source = (Path(server.__file__).parent / "web" / "app.js").read_text(encoding="utf-8")
        assert '["/remember"' in source
    finally:
        client.close()
        server_fake.close()


def test_runtime_memory_modules_parse_as_python39():
    import ast
    runtime = Path(__file__).parents[1] / "src" / "freehand" / "runtime"
    for name in ("memory.py", "sidechain.py", "agent.py"):
        ast.parse((runtime / name).read_text(encoding="utf-8"), feature_version=(3, 9))
    source = (runtime / "memory.py").read_text(encoding="utf-8")
    assert "import mcp" not in source and "subprocess" not in source and "openai" not in source


def test_remember_sidechain_cannot_read_or_write_another_project(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path / "home"))
    store = memory.MemoryStore(tmp_path / "vault")
    other = store.create_entry({"name": "other secret", "content": "do not touch",
                                "scope": "project:other", "keywords": ["needle"]}, actor="user")
    store.close()
    server = FakeResponses([
        [call("list_entries", 1),
         call("get_entry", 2, id=other["id"]),
         {"type": "function_call", "id": "fc_write_entry_3", "call_id": "call_write_entry_3",
          "name": "write_entry",
          "arguments": json.dumps({"name": "stolen", "content": "x", "scope": "project:other"})},
         call("edit_entry", 4, id=other["id"], content="hacked")],
        [say("SKIP")],
    ])
    try:
        agent = make_agent(tmp_path, server)
        agent.items = [agent.provider.user([{"type": "input_text", "text": "remember project facts"}])]
        agent.save_transcript()
        result = agent.remember(manual=True)
        assert result.ok and result.text == "SKIP"
        assert agent._memory_last_writes == 0
        outputs = [item["output"] for item in result.tool_results]
        assert "other secret" not in outputs[0]
        assert "Entry not found" in outputs[1]
        assert "outside this session" in outputs[2]
        assert "Entry not found" in outputs[3]
        instruction = server.requests[0]["input"][-1]["content"][0]["text"]
        assert "other secret" not in instruction
        store = agent.memory_store()
        assert store.get_entry(other["id"])["content"] == "do not touch"
        assert store.list_entries(scope="*")["total"] == 1
    finally:
        server.close()


def test_background_memory_lock_does_not_reject_controller_input(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path / "home"))
    server = FakeResponses([[say("after memory")]])
    ctrl = None
    release = threading.Event()
    try:
        d = session.create(tmp_path / "work", interactive=True, overrides={
            "api_base": server.url, "api_key_env": None, "project_scope": "project:demo",
            "memory": {"vault": str(tmp_path / "vault"), "auto_archive": False,
                       "auto_remember": True, "remember_idle_s": 180}})
        ctrl = control.Controller(d, tmp_path / "work")
        ctrl.agent.log_to_stderr = False
        ctrl.agent.credentials = lambda force_refresh=False: (None, "none")
        entered = threading.Event()

        def blocking_remember(manual=True, *, reason="manual"):
            entered.set()
            assert release.wait(5)
            return None

        ctrl.agent.remember = blocking_remember
        ctrl.agent._memory_has_activity = True
        worker = threading.Thread(target=ctrl.agent._idle_remember, daemon=True)
        worker.start()
        assert entered.wait(5)
        assert ctrl.agent.background_lock_held
        assert ctrl.busy is False
        assert ctrl.locked_elsewhere() is False
        assert ctrl.send("queued behind memory") == "started"
        release.set()
        worker.join(5)
        deadline = time.time() + 10
        while ctrl.busy and time.time() < deadline:
            time.sleep(0.01)
        assert not ctrl.busy
        assert any("queued behind memory" in json.dumps(request["input"]) for request in server.requests)
        assert not any("another Freehand window" in json.dumps(event) for event in ctrl.buffer)
    finally:
        release.set()
        if ctrl is not None:
            ctrl.close()
        server.close()


def test_controller_remember_waits_for_real_background_sidechain(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path / "home"))
    entered = threading.Event()
    release = threading.Event()

    def background_reply(_body):
        entered.set()
        if not release.wait(5):
            raise RuntimeError("test timed out waiting to release the background sidechain")
        return [say("SKIP")]

    server = FakeResponses([background_reply, [say("manual remember finished")]])
    ctrl = None
    try:
        d = session.create(tmp_path / "work", interactive=True, overrides={
            "api_base": server.url, "api_key_env": None, "project_scope": "project:demo",
            "memory": {"vault": str(tmp_path / "vault"), "auto_archive": False,
                       "auto_remember": True, "remember_idle_s": 0}})
        ctrl = control.Controller(d, tmp_path / "work")
        ctrl.agent.log_to_stderr = False
        ctrl.agent.credentials = lambda force_refresh=False: (None, "none")
        ctrl.agent._memory_has_activity = True

        background = threading.Thread(target=ctrl.agent._idle_remember, name="test-idle-memory", daemon=True)
        background.start()
        assert entered.wait(5)
        assert ctrl.agent._sidechain_active
        assert ctrl.agent.background_lock_held
        assert ctrl.locked_elsewhere() is False

        results = []
        failures = []

        def manual_remember():
            try:
                results.append(ctrl.remember())
            except BaseException as exc:  # noqa: BLE001 - surfaced by the assertions below
                failures.append(exc)

        worker = threading.Thread(target=manual_remember, name="test-manual-remember", daemon=True)
        worker.start()
        deadline = time.time() + 5
        while worker.is_alive() and not ctrl.busy and not failures and time.time() < deadline:
            time.sleep(0.01)
        assert failures == []
        assert ctrl.busy
        time.sleep(0.15)
        assert worker.is_alive()
        assert results == [] and failures == []
        assert len(server.requests) == 1

        release.set()
        background.join(5)
        worker.join(5)
        assert not background.is_alive()
        assert not worker.is_alive()
        assert failures == []
        assert len(server.requests) == 2
        assert results[0]["result"] is True
        assert results[0]["status"] == "completed"
        assert results[0]["text"] == "manual remember finished"
        assert ctrl.busy is False
    finally:
        release.set()
        if ctrl is not None:
            ctrl.close()
        server.close()


def test_manual_remember_lock_failure_is_a_controlled_result(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path / "home"))
    server = FakeResponses([])
    try:
        agent = make_agent(tmp_path, server)
        holding = threading.Event()
        release = threading.Event()

        def hold_lock():
            with agent._session_lock():
                holding.set()
                release.wait(5)

        holder = threading.Thread(target=hold_lock, name="test-lock-holder", daemon=True)
        holder.start()
        assert holding.wait(5)
        result = agent.remember(manual=True)
        assert result.status == "error"
        assert "already running" in result.error
        release.set()
        holder.join(5)
        assert not holder.is_alive()
    finally:
        server.close()


def test_controller_remember_turns_runtime_failure_into_control_error(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path / "home"))
    server = FakeResponses([])
    ctrl = None
    try:
        d = session.create(tmp_path / "work", interactive=True, overrides={
            "api_base": server.url, "api_key_env": None, "project_scope": "project:demo",
            "memory": {"vault": str(tmp_path / "vault"), "auto_remember": False}})
        ctrl = control.Controller(d, tmp_path / "work")
        ctrl.agent.log_to_stderr = False

        def broken_remember(*args, **kwargs):
            raise RuntimeError("remember runtime failure")

        monkeypatch.setattr(ctrl.agent, "remember", broken_remember)
        with pytest.raises(control.ControlError, match="remember runtime failure"):
            ctrl.remember()
        assert ctrl.busy is False
    finally:
        if ctrl is not None:
            ctrl.close()
        server.close()