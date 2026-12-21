"""Same-cache handoff letters, complete-turn retention, and isolated sidechains."""
from __future__ import annotations

import ast
import copy
import json
from pathlib import Path

import pytest

from fakes import FakeResponses, call, load_runtime, make_session, say, transcript
from fake_providers import FakeAnthropic, FakeChat, text as anthropic_text
from freehand.runtime import compaction as c, handoff as h, media, providers


LETTER = """
## 当前目标与硬性约束
Finish the harness.
## 已确认的事实与踩坑
The runtime is Python 3.9.
## 已完成改动（精确文件路径、关键符号、验证结果）
src/freehand/runtime/handoff.py: prepare(); tests passed.
## 此刻现场状态（刚才做到哪一步、当前阻塞点）
Writing the letter.
## 未完成与下一步
Wire the next feature.
""".strip()


def user(text):
    return {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}


def assistant(text):
    return {"type": "message", "role": "assistant",
            "content": [{"type": "output_text", "text": text}]}


def exchange(q, a):
    return [user(q), assistant(a)]


def history():
    return [*exchange("old question", "old answer"),
            *exchange("middle question", "middle answer"),
            *exchange("latest question", "latest answer")]


def make_agent(tmp_path, url, provider=providers.RESPONSES, **config):
    opts = {"enabled": True, "keep_recent_tokens": 1}
    opts.update(config.pop("handoff", {}))
    hdir = make_session(tmp_path, url, provider=provider, handoff=opts, **config)
    mod = load_runtime(hdir)
    agent = mod.Agent(hdir)
    agent.load_config()
    agent.provider = mod._providers.get(provider)
    agent.credentials = lambda force_refresh=False: ("test-key", "api_key")
    agent.load_prompt()
    agent.items = providers.convert(history(), providers.RESPONSES, provider)
    agent.save_transcript()
    agent.save_meta()
    return agent, mod


def scripted(provider, output):
    if provider == providers.RESPONSES:
        return FakeResponses([[say(output)]])
    if provider == providers.CHAT:
        return FakeChat([{"content": output}])
    return FakeAnthropic([[anthropic_text(output)]])


@pytest.mark.parametrize("provider", [providers.RESPONSES, providers.CHAT, providers.ANTHROPIC])
def test_request_has_exact_prefix_prompt_and_tools_and_replaces_only_old_turns(tmp_path, provider):
    server = scripted(provider, LETTER)
    try:
        agent, mod = make_agent(tmp_path, server.url, provider)
        original = copy.deepcopy(agent.items)
        cfg = copy.deepcopy(agent.cfg)
        if provider == providers.RESPONSES:
            body = agent.provider.body(agent, False)
            prefix_key = "input"
        elif provider == providers.CHAT:
            body = agent.provider.body(agent)
            prefix_key = "messages"
        else:
            body = agent.provider.params(agent)
            prefix_key = "messages"
        assert agent.handoff(manual=True)
        sent = server.requests[0]
        assert sent[prefix_key][:-1] == body[prefix_key]
        assert sent["model"] == body["model"]
        assert sent["tools"] == body["tools"]
        if provider == providers.RESPONSES:
            assert sent["instructions"] == body["instructions"]
        elif provider == providers.ANTHROPIC:
            assert sent["system"] == body["system"]
        aux = sent[prefix_key][-1]
        aux_text = json.dumps(aux, ensure_ascii=False)
        assert "Write a handoff letter" in aux_text
        assert "当前目标与硬性约束" in aux_text
        assert agent.items[1:] == original[-2:]
        assert agent.items[0] != original[0]
        letter = c.text(agent.items[0]["content"])
        assert letter.startswith(h.PREFIX) and letter.endswith(h.SUFFIX)
        assert "old answer" not in json.dumps(agent.items)
        assert "middle answer" not in json.dumps(agent.items)
        assert "latest answer" in json.dumps(agent.items)
        assert agent.cfg == cfg
        assert not any("Write a handoff letter" in json.dumps(item) for item in agent.items)
        assert transcript(agent.h) == agent.items
        archives = list(agent.out_dir.glob("handoff-*.json"))
        assert len(archives) == 1
        assert json.loads(archives[0].read_text())["items"] == original
        letters = list((agent.h / "handoffs").glob("*.md"))
        assert len(letters) == 1
        saved = letters[0].read_text()
        assert all(section in saved for section in h.SECTIONS)
        records = [json.loads(line) for line in (agent.log_dir / "journal.jsonl").read_text().splitlines()]
        assert any(r.get("kind") == "handoff" for r in records)
    finally:
        server.close()


def test_previous_letter_is_in_the_request_and_folded_into_one_new_letter(tmp_path):
    server = FakeResponses([[say(LETTER)]])
    try:
        agent, mod = make_agent(tmp_path, server.url)
        old_letter = h.PREFIX + "old settled letter" + h.SUFFIX
        agent.items = [agent.provider.user([{"type": "input_text", "text": old_letter}]), *history()]
        agent.save_transcript()
        assert agent.handoff(manual=True)
        assert "old settled letter" in json.dumps(server.requests[0]["input"])
        assert json.dumps(agent.items).count(json.dumps(h.PREFIX)[1:-1]) == 1
        assert "old settled letter" not in json.dumps(agent.items)
        assert "latest answer" in json.dumps(agent.items)
    finally:
        server.close()


@pytest.mark.parametrize("provider", [providers.RESPONSES, providers.CHAT, providers.ANTHROPIC])
def test_complete_turn_preparation_keeps_tool_pairs_and_trailing_question(tmp_path, provider):
    items = [user("old"), assistant("old answer"), user("current task"),
             {"type": "reasoning", "summary": [], "encrypted_content": "secret"},
             call("bash", 1, command="first"),
             {"type": "function_call_output", "call_id": "call_bash_1", "output": "a" * 4000},
             call("bash", 2, command="second"),
             {"type": "function_call_output", "call_id": "call_bash_2", "output": "b" * 1000},
             assistant("finished"), user("new question")]
    native = providers.convert(items, providers.RESPONSES, provider)
    result = h.prepare(native, 1)
    assert result is not None
    assert result["history"] == native[:2]
    assert result["kept"] == native[2:]
    assert providers.get(provider).open_calls(result["kept"]) == []
    text = json.dumps(result["kept"])
    assert "first" in text and "second" in text and "finished" in text and "new question" in text
    assert "old" not in json.dumps(result["kept"])


def test_settings_defaults_threshold_and_new_session_opt_in(tmp_path):
    assert h.DEFAULTS["enabled"] is False
    assert h.settings({})["threshold_ratio"] == 0.78
    cfg = {"context_window": 1_000_000, "handoff": {"enabled": True}}
    assert h.threshold(cfg, h.settings(cfg)) == 780_000
    cfg["handoff"].update(threshold_tokens=500_000, model_overrides={
        "anthropic/my-model": {"threshold_tokens": 900_000, "keep_recent_tokens": 12000,
                               "threshold_ratio": 0.5}})
    assert h.threshold(cfg, h.settings(cfg)) == 500_000
    cfg.update(provider="anthropic", model="my-model")
    resolved = h.settings(cfg)
    assert h.threshold(cfg, resolved) == 500_000
    assert resolved["keep_recent_tokens"] == 12000
    assert h.threshold({}, h.settings({})) is None
    assert h.threshold({}, h.settings({"handoff": {"threshold_tokens": 1000}})) == 1000

    from freehand import session
    fresh = session.new_config(tmp_path, interactive=True)
    assert fresh["handoff"]["enabled"] is True
    assert fresh["handoff"]["keep_recent_tokens"] == 16384
    assert session.new_config(tmp_path, interactive=True,
                              overrides={"handoff": {"enabled": False}})["handoff"]["enabled"] is False
    assert session.new_config(tmp_path, interactive=True,
                              overrides={"handoff": {"keep_recent_tokens": 5}})["handoff"]["enabled"] is True


@pytest.mark.parametrize("value", [True, [], {"enabled": "true"}, {"threshold_ratio": 0},
                                  {"threshold_ratio": 1.1}, {"threshold_ratio": True},
                                  {"threshold_tokens": 0}, {"keep_recent_tokens": -1},
                                  {"model_overrides": []}, {"model_overrides": {"bad": {}}},
                                  {"model_overrides": {"p/m": {"enabled": False}}}, {"typo": 1}])
def test_invalid_settings(value):
    with pytest.raises(ValueError):
        h.validate(value)


@pytest.mark.parametrize("bad", ["empty", "incomplete", "refusal", "tool", "missing", "error", "cancel"])
def test_failed_generation_leaves_transcript_and_no_success_artifacts(tmp_path, bad):
    server = FakeResponses([])
    try:
        agent, mod = make_agent(tmp_path, server.url)
        original = copy.deepcopy(agent.items)
        cfg = copy.deepcopy(agent.cfg)
        agent.meta["last_context_tokens"] = 4321
        agent.request_ends = [1, 2]
        events = []
        agent.observer = lambda kind, data: events.append((kind, data))

        def respond():
            if bad == "cancel":
                raise mod.Cancelled()
            if bad == "error":
                raise mod.ModelError(400, "handoff failed")
            if bad == "tool":
                output = [call("bash", 9, command="false")]
            elif bad == "empty":
                output = [say("")]
            elif bad == "incomplete":
                return {"status": "incomplete", "output": [say(LETTER)],
                        "usage": {"input_tokens": 1, "output_tokens": 1}}
            elif bad == "refusal":
                return {"status": "completed", "output": [say(LETTER)], "refusal": {"type": "refusal"},
                        "usage": {"input_tokens": 1, "output_tokens": 1}}
            else:
                output = [say("not the required letter")]
            return {"status": "completed", "output": output,
                    "usage": {"input_tokens": 1, "output_tokens": 1}}

        agent.call_model = respond
        if bad == "cancel":
            with pytest.raises(mod.Cancelled):
                agent.handoff(manual=True)
        else:
            assert not agent.handoff(manual=True)
        assert agent.items == original and transcript(agent.h) == original
        assert agent.cfg == cfg
        assert agent.meta["last_context_tokens"] == 4321
        assert agent.request_ends == [1, 2]
        assert not list(agent.out_dir.glob("handoff-*.json"))
        assert not (agent.h / "handoffs").exists() or not list((agent.h / "handoffs").glob("*.md"))
        assert any(kind == "handoff_failed" for kind, _ in events)
        assert not any(kind == "handoff" for kind, _ in events)
    finally:
        server.close()


def test_sidechain_tool_allowlist_and_main_transcript_isolation(tmp_path):
    server = FakeResponses([])
    try:
        agent, mod = make_agent(tmp_path, server.url)
        original = copy.deepcopy(agent.items)
        seen = []
        replies = [
            {"status": "completed", "output": [call("memory_write", 1, title="T", text="body")],
             "usage": {"input_tokens": 1, "output_tokens": 1}},
            {"status": "completed", "output": [say("remembered")],
             "usage": {"input_tokens": 1, "output_tokens": 1}},
        ]
        agent.call_model = lambda: replies.pop(0)
        result = mod._sidechain.run(agent, "remember this", tools=agent.tools,
                                   allowed_tools=("memory_write",),
                                   executor=lambda name, args: seen.append((name, args)) or "written",
                                   purpose="remember")
        assert result.ok and result.text == "remembered"
        assert seen == [("memory_write", {"title": "T", "text": "body"})]
        assert result.tool_results[0]["output"] == "written"
        assert agent.items == original
        assert "memory_write" in json.dumps(result.items)
        assert "remembered" in json.dumps(result.items)
        assert "remembered" not in json.dumps(agent.items)

        agent.call_model = lambda: {"status": "completed", "output": [call("bash", 1, command="false")],
                                    "usage": {"input_tokens": 1, "output_tokens": 1}}
        denied = mod._sidechain.run(agent, "do not run this", tools=agent.tools,
                                   allowed_tools=("memory_write",), executor=lambda name, args: "no")
        assert denied.status == "tool_not_allowed"
        assert denied.tool_calls[0]["name"] == "bash"
        assert agent.items == original
    finally:
        server.close()


def test_sidechain_request_shares_transport_cancellation_and_cache_prefix(tmp_path):
    server = FakeResponses([])
    try:
        agent, mod = make_agent(tmp_path, server.url)
        original = agent.items
        cfg = agent.cfg
        prompt = agent.prompt
        tools = agent.tools

        def respond():
            req = agent._summary_request
            assert req is not None and req.agent is agent
            assert req.items[:-1] == original
            assert req.items[-1]["content"][0]["text"] == "auxiliary"
            assert req.prompt == prompt and req.tools == tools and req.cfg["model"] == cfg["model"]
            sentinel = object()
            req._resp = sentinel
            assert agent._resp is sentinel
            req._resp = None
            req.request_ends.append(1)
            assert agent.request_ends == []
            return {"status": "completed", "output": [say("ok")],
                    "usage": {"input_tokens": 1, "output_tokens": 1}}

        agent.call_model = respond
        result = mod._sidechain.run(agent, "auxiliary")
        assert result.ok and result.text == "ok"
        assert agent.items is original and agent.cfg is cfg and agent.prompt == prompt
        assert agent._summary_request is None and not agent._sidechain_active
        assert agent.request_ends == []
    finally:
        server.close()


def test_automatic_handoff_uses_78_percent_and_keeps_new_question(tmp_path):
    server = FakeResponses([[say(LETTER)], [say("finished")]])
    try:
        agent, mod = make_agent(tmp_path, server.url, context_window=500)
        agent.items = [*history(), user("brand new question")]
        agent.save_transcript()
        events = []
        agent.observer = lambda kind, data: events.append((kind, data))
        assert agent.run_turn(interactive=True) == ("replied", "finished")
        assert len(server.requests) == 2
        assert "Write a handoff letter" in json.dumps(server.requests[0]["input"][-1])
        assert server.requests[1]["input"][0]["content"][0]["text"].startswith(h.PREFIX)
        assert server.requests[1]["input"][-1]["content"][0]["text"] == "brand new question"
        assert any(kind == "handoff" and data["reason"] == "threshold" for kind, data in events)
        assert "latest answer" in json.dumps(server.requests[1]["input"])
    finally:
        server.close()


def test_rejected_handoff_restores_history_and_stops_without_writing_another_letter(tmp_path):
    # As after compaction: a letter replaced the history, so retrying the restored one would pay for another letter.
    error = json.dumps({"type": "error", "error": {"type": "invalid_request_error",
                                                   "message": "messages.1.content: invalid type"}})
    server = FakeAnthropic([[anthropic_text(LETTER)], ("error", 400, error)])
    try:
        agent, mod = make_agent(tmp_path, server.url, provider=providers.ANTHROPIC, context_window=500)
        thinking = {"type": "thinking", "thinking": "weighing the answer", "signature": "c2ln"}
        agent.items[-1] = {"role": "assistant", "content": [thinking, anthropic_text("latest answer")]}
        agent.items.append({"role": "user", "content": [{"type": "text", "text": "brand new question"}]})
        agent.save_transcript()
        original = copy.deepcopy(agent.items)
        status, reason = agent.run_turn(interactive=True)
        assert status == "error" and "Restored the original" in reason and "invalid type" in reason
        assert len(server.requests) == 2
        sent = json.dumps(server.requests[1]["messages"], ensure_ascii=False)
        # Thinking is bound to the replaced prefix: the kept turns go without it, the archive keeps it.
        assert h.PREFIX[:40] in sent and "latest answer" in sent and "weighing the answer" not in sent
        assert agent.items == original == transcript(agent.h) and not agent.edited_pending
        archive, = agent.out_dir.glob("handoff-*.json")
        assert json.loads(archive.read_text())["items"] == original
        records = [json.loads(line) for line in (agent.log_dir / "journal.jsonl").read_text().splitlines()]
        assert [r["kind"] for r in records if r.get("kind") in ("handoff", "transcript_revert")] == [
            "handoff", "transcript_revert"]
        assert [r["reason"] for r in records if r.get("kind") == "transcript_revert"] == ["handoff"]
        assert "rejected the handoff letter" in reason
    finally:
        server.close()


def test_overflow_handoff_retries_once_with_chat_provider(tmp_path):
    server = FakeChat([
        ("error", 400, json.dumps({"error": {"message": "prompt is too long"}})),
        {"content": LETTER},
        {"content": "recovered"},
    ])
    try:
        agent, mod = make_agent(tmp_path, server.url, provider=providers.CHAT,
                                handoff={"enabled": True, "threshold_tokens": 10_000_000})
        assert agent.run_turn(interactive=True) == ("replied", "recovered")
        assert len(server.requests) == 3
        assert "Write a handoff letter" in json.dumps(server.requests[1]["messages"][-1])
        assert server.requests[2]["messages"][1]["content"].startswith(h.PREFIX)
    finally:
        server.close()


def test_manual_tui_handoff_and_compact_alias_do_not_submit(tmp_path):
    from freehand import ui
    assert "/handoff" in ui.COMMANDS and "/compact" in ui.COMMANDS
    app = object.__new__(ui.Interactive)
    app.agent = type("A", (), {"handoff": lambda self, manual=True: True,
                                "reset_cancel": lambda self: None})()
    app.wait = lambda label, work: (True, work())
    app.say = lambda *args, **kwargs: None
    app.command("/handoff")
    app.command("/compact")


def test_web_commands_and_session_handoff_action(tmp_path):
    from test_server import Client
    from freehand import server, session
    server_fake = FakeResponses([[say(LETTER)]])
    client = Client(tmp_path)
    try:
        session.save_setting("api_base", server_fake.url)
        session.set_trust(tmp_path, True)
        status, made = client.request("/api/sessions", {})
        assert status == 200
        sid = made["id"]
        ctrl = client.hub.controller(sid)
        assert ctrl.agent.cfg["handoff"]["enabled"] is True
        ctrl.agent.items = history()
        ctrl.agent.save_transcript()
        ctrl.agent.save_meta()
        seen = []
        client.events(sid, seen)
        status, data = client.request(f"/api/sessions/{sid}/handoff", {})
        assert status == 200 and data["result"] is True and data["state"]["busy"] is False
        assert data["history"]
        assert any(event["type"] == "handoff" for event in data["history"])
        assert all("Write a handoff letter" not in str(event) for event in data["history"])
        wait_types = [event["type"] for event in seen]
        assert "handoff_start" in wait_types and "handoff" in wait_types and "idle" in wait_types
        source = (Path(server.__file__).parent / "web" / "app.js").read_text()
        assert '["/handoff"' in source and '["/compact"' in source
    finally:
        client.close()
        server_fake.close()


def test_runtime_handoff_modules_parse_as_python39():
    runtime = Path(__file__).parents[1] / "src" / "freehand" / "runtime"
    for name in ("sidechain.py", "handoff.py", "agent.py", "compaction.py"):
        ast.parse((runtime / name).read_text(), feature_version=(3, 9))


def test_memory_note_alone_is_not_foldable_handoff_history(tmp_path):
    server = FakeResponses([[say(LETTER)]])
    try:
        agent, mod = make_agent(tmp_path, server.url)
        note = agent.provider.note("<aelios-memory>\n<core>core</core>\n</aelios-memory>")
        agent.items = [note, user("only question"), assistant("only answer")]
        agent.save_transcript()
        assert mod._handoff.prepare(agent.items, 16384) is None
        assert agent.handoff(manual=True) is False
        assert server.requests == []
        assert agent.items[1:] == [user("only question"), assistant("only answer")]

        # With two real exchanges the note may be folded, but only together with a real exchange.
        agent.items = [note, *exchange("old question", "old answer"),
                       *exchange("latest question", "latest answer")]
        prepared = mod._handoff.prepare(agent.items, 1)
        assert prepared is not None
        assert any("old question" in json.dumps(item) for item in prepared["history"])
    finally:
        server.close()


def test_automatic_handoff_rebases_current_turn_image_folding(tmp_path):
    from test_media import png_bytes

    image = png_bytes(24, 24)
    key = media.key_for(image)
    server = FakeResponses([
        [say(LETTER)],
        [say('Seen.<pic-summary n="1">A red square.</pic-summary>')],
    ])
    try:
        agent, mod = make_agent(tmp_path, server.url,
                                handoff={"threshold_tokens": 1, "keep_recent_tokens": 1})
        status, _ = agent.submit("Look", [mod.image_part(image)])
        assert status == "replied"
        assert "input_image" in json.dumps(server.requests[1]["input"])  # the main model saw it
        saved = transcript(agent.h)
        assert "input_image" not in json.dumps(saved)
        assert "base64" not in json.dumps(saved)
        assert f"attached picture key={key}" in json.dumps(saved)
        folds = [json.loads(line) for line in (agent.log_dir / "journal.jsonl").read_text().splitlines()
                 if '"image_fold"' in line]
        assert folds and folds[-1]["folded"] == 1
    finally:
        server.close()


def test_overflow_handoff_keeps_read_image_inside_the_fold_range(tmp_path):
    from test_media import png_bytes

    image = png_bytes(30, 20)
    path = tmp_path / "work" / "diagram.png"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(image)
    server = FakeResponses([
        [say(LETTER)],
        [call("read_image", 1, path_or_key=str(path), question="what shape?")],
        [say('A diagram.<pic-summary n="1">A diagram.</pic-summary>')],
    ])
    try:
        agent, mod = make_agent(tmp_path, server.url,
                                handoff={"threshold_tokens": 10_000_000, "keep_recent_tokens": 1},
                                harness_tools=True, keep_reasoning_items=False)
        original = agent.call_model
        main_calls = {"n": 0}

        def call_model():
            if agent._sidechain_active:
                return original()
            main_calls["n"] += 1
            if main_calls["n"] == 1:
                raise mod.ModelError(413, "context length exceeded")
            return original()

        agent.call_model = call_model
        status, _ = agent.submit("Open the diagram")
        assert status == "replied"
        saved = transcript(agent.h)
        assert "input_image" not in json.dumps(saved)
        assert "base64" not in json.dumps(saved)
        assert f"attached picture key={media.key_for(image)}" in json.dumps(saved)
        folds = [json.loads(line) for line in (agent.log_dir / "journal.jsonl").read_text().splitlines()
                 if '"image_fold"' in line]
        assert folds and folds[-1]["folded"] == 1
    finally:
        server.close()