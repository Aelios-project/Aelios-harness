"""Background bash jobs: a timeout is no longer a kill, while an explicit user interrupt still is."""
from __future__ import annotations

import re
import threading
import time
from pathlib import Path

from fakes import FakeResponses, call, load_runtime, make_session, say, transcript
from freehand import session
from freehand.runtime import jobs
from freehand.runtime.agent import tool_specs


def make_agent(tmp_path: Path, **config):
    h = make_session(tmp_path, "http://127.0.0.1:1", harness_tools=True, **config)
    agent = load_runtime(h).Agent(h)
    agent.log_to_stderr = False
    agent.load_config()
    return h, agent


def field(result: str, name: str) -> str:
    match = re.search(rf"^{re.escape(name)}: (.+)$", result, re.M)
    assert match, result
    return match.group(1).strip()


def wait_for_status(agent, job_id: str, statuses: set[str], timeout: float = 8.0) -> dict:
    deadline = time.monotonic() + timeout
    job = agent.job_store.get(job_id)
    while job["status"] not in statuses and time.monotonic() < deadline:
        time.sleep(0.05)
        job = agent.job_store.get(job_id)
    assert job["status"] in statuses, job
    return job


def test_new_sessions_enable_coding_tools_while_runtime_only_keeps_bash():
    config = session.new_config(Path.cwd(), interactive=True)
    assert config["harness_tools"] is True
    assert [spec["name"] for spec in tool_specs("someone")] == ["bash"]
    assert [spec["name"] for spec in tool_specs("someone", harness_tools=True)] == ["bash", "job", "read_image", "edit"]


def test_timeout_keeps_command_running_and_records_final_exit_and_full_log(tmp_path):
    _, agent = make_agent(tmp_path)
    assert [spec["name"] for spec in agent.tools] == [
        "bash", "job", "read_image", "edit", "grep", "web_fetch", "web_search"]
    started = time.monotonic()
    result = agent.tool_bash(
        {"command": "printf 'first-%s\\n' line; sleep 2; printf 'second-%s\\n' line; exit 7", "timeout_s": 1}, 1)
    elapsed = time.monotonic() - started

    assert elapsed < 2.5, elapsed
    assert "[still running after 1s; it continues in the background]" in result
    job_id = field(result, "job_id")
    log_path = Path(field(result, "log"))
    assert job_id.startswith("job_")
    assert log_path.parent == agent.job_store.log_dir
    assert field(result, "status") == "running"
    assert agent.job_store.get(job_id)["status"] == "running"

    job = wait_for_status(agent, job_id, {"failed"})
    assert job["exit_code"] == 7
    text = log_path.read_text(encoding="utf-8")
    assert "first-line" in text and "second-line" in text
    assert "$ printf" in text


def test_job_tool_lists_and_reads_only_new_bytes(tmp_path):
    _, agent = make_agent(tmp_path)
    result = agent.tool_bash(
        {"command": "printf 'first-%s\\n' line; sleep 3; printf 'second-%s\\n' line", "timeout_s": 1}, 1)
    job_id = field(result, "job_id")

    listed = agent.tool_job({"action": "list"})
    assert job_id in listed and "running" in listed

    first = agent.tool_job({"action": "read", "job_id": job_id, "offset": 0})
    assert "first-line" in first
    assert "second-line" not in first
    cursor = int(field(first, "next_cursor"))
    assert cursor == int(field(first, "next_offset"))

    assert "[no new output]" in agent.tool_job({"action": "read", "job_id": job_id, "cursor": cursor})
    wait_for_status(agent, job_id, {"completed"})
    final = agent.tool_job({"action": "read", "job_id": job_id, "cursor": cursor})
    assert "second-line" in final
    assert "first-line" not in final
    assert field(final, "status") == "completed"
    assert (first + final).count("first-line") == 1
    assert (first + final).count("second-line") == 1


def test_job_stop_kills_the_process_group_and_records_stopped(tmp_path):
    _, agent = make_agent(tmp_path)
    result = agent.tool_bash({"command": "printf 'ready\\n'; sleep 60", "timeout_s": 1}, 1)
    job_id = field(result, "job_id")
    job = agent.job_store.get(job_id)

    started = time.monotonic()
    stopped = agent.tool_job({"action": "stop", "job_id": job_id})
    assert time.monotonic() - started < 5
    assert field(stopped, "status") == "stopped"
    assert agent.job_store.get(job_id)["status"] == "stopped"
    assert jobs.process_identity(int(job["pid"])) is None
    assert "ready" in Path(job["log_path"]).read_text(encoding="utf-8")


def test_missing_invalid_and_stale_jobs_have_safe_states(tmp_path):
    _, agent = make_agent(tmp_path)
    assert "requires a job_id" in agent.tool_job({"action": "read"})
    assert "invalid job_id" in agent.tool_job({"action": "read", "job_id": "../../auth.json"})
    assert "unknown job_id" in agent.tool_job({"action": "stop", "job_id": "job_doesnotexist"})

    job = agent.job_store.create_job(
        session_id=agent.h.name, command="already gone", cwd=str(tmp_path), pid=999999,
        pgid=999999, start_identity="stale:identity", timeout_s=1,
    )
    stale = agent.job_store.get(job["id"])
    assert stale["status"] == "unknown"
    assert stale["exit_code"] is None


def test_explicit_cancel_kills_the_active_command_instead_of_backgrounding_it(tmp_path):
    _, agent = make_agent(tmp_path)
    work = tmp_path / "work"
    outcome: list[BaseException] = []

    def run() -> None:
        try:
            agent.tool_bash({"command": "echo $$ > shell.pid; sleep 30", "timeout_s": 20}, 1)
        except BaseException as exc:  # noqa: BLE001
            outcome.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    pid_file = work / "shell.pid"
    deadline = time.monotonic() + 5
    while not pid_file.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert pid_file.exists()
    pid = int(pid_file.read_text())
    agent.cancel()
    thread.join(5)

    assert not thread.is_alive()
    assert outcome and type(outcome[0]).__name__ == "Cancelled"
    assert jobs.process_identity(pid) is None
    assert agent.job_store.list(session_id=agent.h.name) == []


def test_job_tool_is_dispatched_by_the_agent_loop(tmp_path):
    srv = FakeResponses([[call("job", 1, action="list")], [say("done")]])
    try:
        h = make_session(tmp_path, srv.url, harness_tools=True)
        agent = load_runtime(h).Agent(h)
        agent.log_to_stderr = False
        assert agent.run() == 0
    finally:
        srv.close()
    outputs = [item["output"] for item in transcript(h) if item.get("type") == "function_call_output"]
    assert outputs == ["job: no background jobs for this session"]


def test_process_identity_requires_concrete_matching_start_identities():
    assert jobs.identity_matches("ps:Mon Jan  1 00:00:00 2026", "ps:Mon Jan  1 00:00:00 2026")
    assert not jobs.identity_matches("ps:old", "ps:new")
    assert not jobs.identity_matches(None, "proc:1")
    assert not jobs.identity_matches("", "proc:1")
    assert not jobs.identity_matches("pid:123", "proc:2")
    assert not jobs.identity_matches("ps:old", "pid:123")
    assert not jobs.identity_matches("pid:123", "pid:123")
    assert not jobs.identity_matches("ps:old", None)