"""The native grep tool: a small schema over a pinned sift-light stdio MCP server, offline."""
from __future__ import annotations

import json

import pytest

from fakes import FakeResponses, call, make_session, say, transcript
from freehand import mcp, session
from freehand.runtime import grep
from freehand.runtime.agent import Agent, invalid_arguments, tool_specs


class FakeMcpClient:
    """A stand-in for mcp.Client: records the spec and calls, returns or raises what the test set."""

    instances: list["FakeMcpClient"] = []
    result: dict = {"content": [{"type": "text", "text": "found"}]}
    failure: BaseException | None = None

    def __init__(self, name, spec, timeout=0):
        self.name = name
        self.spec = spec
        self.timeout = timeout
        self.calls: list[tuple[str, dict]] = []
        self.entered = False
        self.closed = False
        FakeMcpClient.instances.append(self)

    def __enter__(self):
        self.entered = True
        return self

    def __exit__(self, *exc):
        self.closed = True

    def call(self, tool, arguments):
        self.calls.append((tool, arguments))
        if FakeMcpClient.failure is not None:
            raise FakeMcpClient.failure
        return FakeMcpClient.result


@pytest.fixture(autouse=True)
def offline_sift(monkeypatch):
    """Never start npx or Node: the fake client records everything the tests need."""
    FakeMcpClient.instances = []
    FakeMcpClient.result = {"content": [{"type": "text", "text": "found"}]}
    FakeMcpClient.failure = None
    grep.close_all()
    monkeypatch.setattr(mcp, "Client", FakeMcpClient)
    monkeypatch.setattr(grep, "_node_problem", lambda: None)
    yield
    grep.close_all()


def config(**overrides):
    cfg = {"grep": {"enabled": True, "package": "sift-light@1.1.2-2", "timeout_s": 120},
           "tool_output_max_chars": 40000}
    cfg.update(overrides)
    return cfg


def only_request() -> tuple[str, dict]:
    assert len(FakeMcpClient.instances) == 1
    client = FakeMcpClient.instances[0]
    assert client.entered and not client.closed
    assert len(client.calls) == 1
    return client.calls[0]


def test_new_search_maps_fields_and_pins_strict_scope(tmp_path):
    text = grep.search({
        "pattern": "needle", "path": "src", "glob": ["*.py", "*.md"], "literal": True,
        "ignore_case": True, "context": 3, "limit": 5,
    }, config(), tmp_path)

    assert text == "found"
    tool, request = only_request()
    assert tool == "sift-light"
    assert request == {"pattern": "needle", "scope": "strict", "path": "src",
                       "glob": ["*.py", "*.md"], "literal": True, "ignoreCase": True,
                       "context": 3, "limit": 5}
    assert "mode" not in request and "concept" not in json.dumps(request)


def test_new_search_omits_unprovided_fields(tmp_path):
    grep.search({"pattern": "x"}, config(), tmp_path)
    assert only_request()[1] == {"pattern": "x", "scope": "strict"}


def test_cursor_continuation_sends_only_the_cursor(tmp_path):
    grep.search({"pattern": "x", "path": "src", "cursor": "opaque-cursor", "context": 4}, config(), tmp_path)
    assert only_request()[1] == {"cursor": "opaque-cursor"}

    grep.close_all()
    FakeMcpClient.instances = []
    grep.search({"cursor": "next-page"}, config(), tmp_path)
    assert only_request()[1] == {"cursor": "next-page"}


def test_client_spec_uses_pinned_npx_package_and_workdir(tmp_path):
    grep.search({"pattern": "x"}, config(), tmp_path)
    client = FakeMcpClient.instances[0]
    assert client.name == "sift-light"
    assert client.spec["command"] == "npx"
    assert client.spec["args"] == ["-y", "--package", "sift-light@1.1.2-2",
                                   "sift-light-mcp", "--stdio"]
    assert client.spec["cwd"] == str(tmp_path)
    assert client.spec["env"] == {"SIFT_LIGHT_MCP_OUTPUT_MODE": "model",
                                  "SIFT_LIGHT_MCP_CWD": str(tmp_path)}
    assert client.timeout == 120


def test_client_is_reused_per_workdir_and_closed_on_error(tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    grep.search({"pattern": "one"}, config(), tmp_path)
    grep.search({"pattern": "two"}, config(), tmp_path)
    assert len(FakeMcpClient.instances) == 1
    assert len(FakeMcpClient.instances[0].calls) == 2

    grep.search({"pattern": "three"}, config(), other)
    assert len(FakeMcpClient.instances) == 2

    FakeMcpClient.failure = RuntimeError("connection lost")
    text = grep.search({"pattern": "four"}, config(), tmp_path)
    assert text.startswith("grep: sift-light failed (RuntimeError: connection lost)")
    assert FakeMcpClient.instances[0].closed
    assert str(tmp_path) not in grep._clients

    FakeMcpClient.failure = None
    grep.search({"pattern": "five"}, config(), tmp_path)
    assert len(FakeMcpClient.instances) == 3       # the failed client was removed and restarted


def test_mcp_error_is_a_clear_tool_error_and_does_not_crash(tmp_path):
    FakeMcpClient.failure = mcp.McpError("server said no")
    text = grep.search({"pattern": "x"}, config(), tmp_path)
    assert text == "grep: sift-light MCP error: server said no"
    assert FakeMcpClient.instances[0].closed and grep._clients == {}


def test_npx_and_node_problems_are_clear(tmp_path, monkeypatch):
    monkeypatch.undo()                       # this test exercises the real node/npx check
    monkeypatch.setattr(grep.shutil, "which", lambda name: None)
    assert "Node.js 22.19+" in grep._node_problem()

    monkeypatch.setattr(grep.shutil, "which", lambda name: f"/usr/bin/{name}")

    class Done:
        stdout = "v22.18.0\n"

    monkeypatch.setattr(grep.subprocess, "run", lambda *args, **kwargs: Done())
    assert "22.19+" in grep._node_problem() and "v22.18.0" in grep._node_problem()

    class NewEnough:
        stdout = "v22.19.0\n"

    monkeypatch.setattr(grep.subprocess, "run", lambda *args, **kwargs: NewEnough())
    assert grep._node_problem() is None


def test_grep_tool_result_extraction_and_bounded_truncation(tmp_path):
    FakeMcpClient.result = {"content": [{"type": "text", "text": "first"}, {"type": "text", "text": "second"}]}
    assert grep.search({"pattern": "x"}, config(), tmp_path) == "first\nsecond"

    FakeMcpClient.result = {"content": [{"type": "text", "text": "x" * 200}]}
    text = grep.search({"pattern": "x"}, config(tool_output_max_chars=40), tmp_path)
    assert len(text) <= 40 and "output truncated" in text
    assert text.startswith("x") and text.endswith("x")


def test_grep_tool_error_result_is_reported(tmp_path):
    FakeMcpClient.result = {"isError": True, "content": [{"type": "text", "text": "bad pattern"}]}
    assert grep.search({"pattern": "["}, config(), tmp_path) == "grep: sift-light error: bad pattern"


def test_disabled_grep_is_not_registered_and_config_defaults_are_pinned(tmp_path):
    assert grep.DEFAULTS == {"enabled": True, "package": "sift-light@1.1.2-2", "timeout_s": 120}
    fresh = session.new_config(tmp_path, interactive=True)
    assert fresh["grep"] == grep.DEFAULTS
    disabled = session.new_config(tmp_path, interactive=True, overrides={"grep": {"enabled": False}})
    assert disabled["grep"]["enabled"] is False
    assert "grep" not in {spec["name"] for spec in tool_specs("someone", harness_tools=True, grep_tool=False)}
    assert "grep" in {spec["name"] for spec in tool_specs("someone", harness_tools=True, grep_tool=True)}
    assert grep.search({"pattern": "x"}, config(grep={"enabled": False}), tmp_path).startswith("grep: disabled")
    assert FakeMcpClient.instances == []


def test_grep_schema_and_argument_validation():
    specs = {spec["name"]: spec for spec in tool_specs("someone", harness_tools=True, grep_tool=True)}
    params = specs["grep"]["parameters"]
    assert params["required"] == ["pattern"]
    assert params["properties"]["context"]["minimum"] == 0
    assert params["properties"]["context"]["maximum"] == 20
    assert params["properties"]["limit"]["minimum"] == 1
    assert params["properties"]["limit"]["maximum"] == 100
    assert params["properties"]["glob"]["anyOf"] == [
        {"type": "string"}, {"type": "array", "items": {"type": "string"}}]

    assert invalid_arguments("grep", {"pattern": "x"}) is None
    assert invalid_arguments("grep", {"cursor": "c"}) is None
    assert invalid_arguments("grep", {}) is not None
    assert invalid_arguments("grep", {"pattern": ""}) is not None
    assert invalid_arguments("grep", {"pattern": "x", "path": 3}) is not None
    assert invalid_arguments("grep", {"pattern": "x", "glob": {"bad": True}}) is not None
    assert invalid_arguments("grep", {"pattern": "x", "literal": "yes"}) is not None
    assert invalid_arguments("grep", {"pattern": "x", "ignore_case": 1}) is not None
    assert invalid_arguments("grep", {"pattern": "x", "context": -1}) is not None
    assert invalid_arguments("grep", {"pattern": "x", "context": 21}) is not None
    assert invalid_arguments("grep", {"pattern": "x", "limit": 0}) is not None
    assert invalid_arguments("grep", {"pattern": "x", "limit": 101}) is not None
    assert invalid_arguments("grep", {"pattern": "x", "limit": True}) is not None
    assert invalid_arguments("grep", {"pattern": "x", "cursor": ""}) is not None


def test_fake_provider_grep_call_returns_sift_text(tmp_path):
    FakeMcpClient.result = {"content": [{"type": "text", "text": "src/a.py:1: needle"}]}
    srv = FakeResponses([
        [call("grep", 1, pattern="needle", literal=True)],
        [say("Found it.")],
    ])
    try:
        h = make_session(tmp_path, srv.url, harness_tools=True)
        agent = Agent(h)
        agent.log_to_stderr = False
        assert agent.run() == 0
    finally:
        srv.close()

    assert [spec["name"] for spec in srv.requests[0]["tools"]] == [
        "bash", "job", "read_image", "edit", "grep", "web_fetch", "web_search"]
    output = next(item for item in transcript(h) if item.get("type") == "function_call_output")
    assert output["output"] == "src/a.py:1: needle"
    tool, request = only_request()
    assert tool == "sift-light"
    assert request == {"pattern": "needle", "scope": "strict", "literal": True}