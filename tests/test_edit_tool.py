"""The native edit tool: exact single-replacement, atomic writes, snapshot-gated undo/rewind."""
from __future__ import annotations

import os
import stat
import threading
import time
from pathlib import Path

import pytest

from fakes import FakeResponses, call, make_session, say, transcript
from freehand import control, session
from freehand.runtime import edit
from freehand.runtime.agent import Agent, invalid_arguments, tool_specs
from repl_driver import wait_until


def test_edit_replaces_one_exact_match_and_reports_its_line(tmp_path):
    path = tmp_path / "a.txt"
    path.write_text("first\nsecond\nthird\n", encoding="utf-8")

    info = edit.edit(path, "second", "changed")

    assert path.read_text(encoding="utf-8") == "first\nchanged\nthird\n"
    assert info == {"path": str(path), "line": 2, "old_lines": 1, "new_lines": 1,
                    "bytes": len(b"first\nchanged\nthird\n")}


def test_edit_zero_or_multiple_matches_never_write(tmp_path):
    missing = tmp_path / "missing.txt"
    missing.write_bytes(b"alpha\nbeta\n")
    before = missing.stat().st_mtime_ns
    with pytest.raises(edit.EditError, match="not found"):
        edit.edit(missing, "gamma", "delta")
    assert missing.read_bytes() == b"alpha\nbeta\n" and missing.stat().st_mtime_ns == before

    repeated = tmp_path / "repeated.txt"
    repeated.write_bytes(b"same\nsame\n")
    with pytest.raises(edit.EditError, match="2 times"):
        edit.edit(repeated, "same", "other")
    assert repeated.read_bytes() == b"same\nsame\n"


def test_edit_rejects_empty_old_string(tmp_path):
    path = tmp_path / "a.txt"
    path.write_text("content", encoding="utf-8")
    with pytest.raises(edit.EditError, match="must not be empty"):
        edit.edit(path, "", "x")
    assert path.read_text(encoding="utf-8") == "content"


def test_edit_preserves_crlf_unicode_and_permissions(tmp_path):
    path = tmp_path / "unicode.txt"
    path.write_bytes("第一行\r\n第二行\r\n".encode("utf-8"))
    os.chmod(path, 0o751)

    edit.edit(path, "第二行", "第二行🙂")

    assert path.read_bytes() == "第一行\r\n第二行🙂\r\n".encode("utf-8")
    assert stat.S_IMODE(path.stat().st_mode) == 0o751


def test_edit_rejects_binary_and_invalid_utf8(tmp_path):
    binary = tmp_path / "binary.dat"
    binary.write_bytes(b"text\x00more")
    with pytest.raises(edit.EditError, match="binary"):
        edit.edit(binary, "text", "changed")
    assert binary.read_bytes() == b"text\x00more"

    invalid = tmp_path / "invalid.txt"
    invalid.write_bytes(b"good\n\xff\xfe\n")
    with pytest.raises(edit.EditError, match="UTF-8"):
        edit.edit(invalid, "good", "changed")
    assert invalid.read_bytes() == b"good\n\xff\xfe\n"


def test_edit_atomic_failure_keeps_original_and_removes_temp(tmp_path, monkeypatch):
    path = tmp_path / "a.txt"
    path.write_text("original", encoding="utf-8")
    before = sorted(p.name for p in tmp_path.iterdir())

    def fail_replace(src, dst):
        raise OSError("simulated disk failure")

    monkeypatch.setattr(edit.os, "replace", fail_replace)
    with pytest.raises(edit.EditError, match="original file is unchanged"):
        edit.edit(path, "original", "replaced")

    assert path.read_text(encoding="utf-8") == "original"
    assert sorted(p.name for p in tmp_path.iterdir()) == before


def test_edit_tool_schema_and_validation():
    specs = {spec["name"]: spec for spec in tool_specs("someone", harness_tools=True, grep_tool=True)}
    assert list(specs) == ["bash", "job", "read_image", "edit", "grep"]
    assert specs["edit"]["parameters"]["required"] == ["path", "old_string", "new_string"]
    assert specs["edit"]["parameters"]["additionalProperties"] is False
    assert "edit" not in {spec["name"] for spec in tool_specs("someone")}
    assert invalid_arguments("edit", {"path": "a", "old_string": "", "new_string": "b"}) is not None
    assert invalid_arguments("edit", {"path": "a", "old_string": "a"}) is not None
    assert invalid_arguments("edit", {"path": "a", "old_string": "a", "new_string": ""}) is None


def test_fake_provider_edit_call_changes_file_and_reports_result(tmp_path):
    srv = FakeResponses([
        [call("edit", 1, path="notes.txt", old_string="hello", new_string="hello world")],
        [say("Edited.")],
    ])
    try:
        h = make_session(tmp_path, srv.url, harness_tools=True)
        target = tmp_path / "work" / "notes.txt"
        target.write_text("hello\n", encoding="utf-8")
        agent = Agent(h)
        agent.log_to_stderr = False
        assert agent.run() == 0
    finally:
        srv.close()

    assert target.read_text(encoding="utf-8") == "hello world\n"
    names = [spec["name"] for spec in srv.requests[0]["tools"]]
    assert names == ["bash", "job", "read_image", "edit", "grep", "web_fetch", "web_search"]
    output = next(item for item in transcript(h) if item.get("type") == "function_call_output")
    assert "edit: " in output["output"] and "notes.txt:1" in output["output"]
    assert "replaced 1 line with 1 line" in output["output"]


def test_edit_waits_for_the_snapshot_gate(tmp_path):
    h = make_session(tmp_path, "http://127.0.0.1:1", harness_tools=True)
    agent = Agent(h)
    agent.log_to_stderr = False
    agent.start()
    target = Path(agent.cfg["workdir"]) / "gated.txt"
    target.write_text("before\n", encoding="utf-8")
    gate = threading.Event()
    agent.tools_gate = gate
    result: list[str] = []

    worker = threading.Thread(target=lambda: result.append(
        agent.tool_edit({"path": str(target), "old_string": "before", "new_string": "after"})))
    worker.start()
    time.sleep(0.2)
    assert target.read_text(encoding="utf-8") == "before\n" and result == []
    gate.set()
    worker.join(5)
    assert not worker.is_alive()
    assert target.read_text(encoding="utf-8") == "after\n"
    assert "replaced 1 line with 1 line" in result[0]


def _run_edit_turn(srv, work: Path, text: str) -> None:
    session.save_setting("api_base", srv.url)
    controller = control.Controller(session.create(work, interactive=True), work)
    try:
        assert controller.send(text) == "started"
        wait_until(lambda: not controller.busy, what="the edit turn")
        return controller
    except BaseException:
        controller.close()
        raise


def test_edit_tool_undo_restores_the_file(tmp_path):
    work = tmp_path / "project"
    work.mkdir()
    target = work / "a.txt"
    target.write_text("one\ntwo\n", encoding="utf-8")
    srv = FakeResponses([
        [call("edit", 1, path=str(target), old_string="two", new_string="TWO")],
        [say("Edited.")],
    ])
    try:
        controller = _run_edit_turn(srv, work, "change two")
        assert target.read_text(encoding="utf-8") == "one\nTWO\n"
        undone = controller.undo()
        assert [f["path"] for f in undone["files"]] == ["a.txt"]
        assert target.read_text(encoding="utf-8") == "one\ntwo\n"
        controller.close()
    finally:
        srv.close()


def test_edit_tool_rewind_restores_the_file(tmp_path):
    work = tmp_path / "project"
    work.mkdir()
    target = work / "a.txt"
    target.write_text("one\ntwo\n", encoding="utf-8")
    srv = FakeResponses([
        [call("edit", 1, path=str(target), old_string="two", new_string="TWO")],
        [say("Edited.")],
    ])
    try:
        controller = _run_edit_turn(srv, work, "change two")
        assert target.read_text(encoding="utf-8") == "one\nTWO\n"
        preview = controller.rewind_preview(0)
        assert [f["path"] for f in preview["files"]] == ["a.txt"]
        controller.rewind(0, "code")
        assert target.read_text(encoding="utf-8") == "one\ntwo\n"
        controller.close()
    finally:
        srv.close()