"""Claude-Projects-style workspaces, immutable memory scopes and the Memory panel."""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from freehand import projects, session
from freehand.runtime import memory
from freehand.runtime.agent import Agent
from test_server import Client


@pytest.fixture()
def repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    (path / "README.md").write_text("# Demo\n", encoding="utf-8")
    return path


@pytest.fixture()
def client(tmp_path):
    c = Client(tmp_path / "hub")
    yield c
    c.close()


def test_slug_is_immutable_scope_and_paths_are_unique(repo, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    first = projects.create("Same Name", repo, instructions="first")
    second = projects.create("Same Name", other, instructions="second")
    assert first["slug"] == "same-name"
    assert second["slug"] == "same-name-2"
    assert first["scope"] == "project:same-name"
    assert (Path(first["instructions_path"]).read_text()) == "first"
    with pytest.raises(projects.ProjectError, match="already a project"):
        projects.create("Duplicate", repo)

    renamed = projects.update(first["slug"], name="A different display name")
    assert renamed["slug"] == first["slug"]
    assert renamed["scope"] == "project:same-name"
    assert projects.get(first["slug"])["name"] == "A different display name"

    thread = session.create(repo, interactive=True)
    config = json.loads((thread / "config.json").read_text())
    info = json.loads((thread / "session.json").read_text())
    assert config["project_id"] == "same-name"
    assert config["project_scope"] == "project:same-name"
    assert info["project_id"] == "same-name"
    # Renaming must not move memory for sessions created afterwards either.
    assert session.new_config(repo, interactive=True)["project_scope"] == "project:same-name"


def test_ensure_for_path_creates_once_and_reuses(repo, tmp_path):
    home = tmp_path / "home"
    first = projects.ensure_for_path(repo, home=home)
    second = projects.ensure_for_path(repo, home=home)
    assert first["name"] == repo.name
    assert first["path"] == str(repo.resolve())
    assert second["slug"] == first["slug"]
    assert len(projects.list_projects(home=home)) == 1


def test_ensure_for_path_is_safe_for_concurrent_callers(repo, tmp_path):
    home = tmp_path / "home"
    with ThreadPoolExecutor(max_workers=8) as pool:
        records = list(pool.map(lambda _: projects.ensure_for_path(repo, home=home), range(8)))
    assert {record["slug"] for record in records} == {records[0]["slug"]}
    assert len(projects.list_projects(home=home)) == 1


def test_session_create_makes_and_reuses_the_folder_project(repo):
    one = session.create(repo, interactive=True)
    record = projects.find_by_path(repo)
    assert record is not None
    two = session.create(repo, interactive=True)
    first = json.loads((one / "config.json").read_text())
    second = json.loads((two / "config.json").read_text())
    assert first["project_id"] == second["project_id"] == record["slug"]
    assert first["project_scope"] == second["project_scope"] == record["scope"]
    assert json.loads((two / "session.json").read_text())["project_id"] == record["slug"]
    assert len(projects.list_projects()) == 1


def test_no_project_and_project_false_stay_global_even_after_agent_start(repo):
    sessions = [session.create(None, interactive=True),
                session.create(repo, interactive=True, project=False)]
    for directory in sessions:
        agent = Agent(directory)
        agent.log_to_stderr = False
        agent.start()
        config = json.loads((directory / "config.json").read_text())
        assert config["project_id"] is None
        assert config["project_scope"] == "global"
        assert json.loads((directory / "session.json").read_text())["project_id"] is None
    assert projects.list_projects() == []


@pytest.mark.parametrize("scope", ["project:custom", "global"])
def test_explicit_project_scope_is_not_replaced_by_the_folder_project(repo, scope):
    directory = session.create(repo, interactive=True, overrides={"project_scope": scope})
    agent = Agent(directory)
    agent.log_to_stderr = False
    agent.start()
    config = json.loads((directory / "config.json").read_text())
    assert config["project_id"] is None
    assert config["project_scope"] == agent.cfg["project_scope"] == scope
    assert projects.list_projects() == []


def test_worktree_session_and_legacy_backfill_bind_original_project(repo, tmp_path):
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    metadata = {"project": str(repo), "branch": "feat", "base": "main"}
    directory = session.create(worktree, interactive=True, worktree=metadata)
    record = projects.find_by_path(repo)
    assert record is not None
    config = json.loads((directory / "config.json").read_text())
    assert config["project_id"] == record["slug"]
    assert config["project_scope"] == record["scope"]
    assert projects.find_by_path(worktree) is None

    legacy = session.create(worktree, interactive=True, worktree=metadata)
    config_path = legacy / "config.json"
    config = json.loads(config_path.read_text())
    config.update(project_id=None, project_scope="global")
    config_path.write_text(json.dumps(config))
    info_path = legacy / "session.json"
    info = json.loads(info_path.read_text())
    assert info["project"] == str(repo)
    info.pop("project_id")
    info_path.write_text(json.dumps(info))

    agent = Agent(legacy)
    agent.log_to_stderr = False
    agent.start()
    assert agent.cfg["project_id"] == record["slug"]
    assert agent.cfg["project_scope"] == record["scope"]
    saved = json.loads(config_path.read_text())
    assert saved["project_id"] == record["slug"]
    assert saved["project_scope"] == record["scope"]
    assert [item["path"] for item in projects.list_projects()] == [str(repo.resolve())]


def test_agent_start_backfills_legacy_session_without_moving_global_memory(repo, tmp_path):
    vault = tmp_path / "vault"
    store = memory.MemoryStore(vault)
    global_entry = store.create_entry({"name": "Old global", "content": "shared", "scope": "global"},
                                      actor="user")
    store.close()
    directory = session.create(repo, interactive=True, project=False,
                               overrides={"memory": {"vault": str(vault)}})
    info_path = directory / "session.json"
    info = json.loads(info_path.read_text())
    info.pop("project", None)                 # older session.json files predate the project field
    info.pop("project_id", None)
    info_path.write_text(json.dumps(info))
    config_path = directory / "config.json"
    config = json.loads(config_path.read_text())
    config.update(project_id=None, project_scope="global")
    config_path.write_text(json.dumps(config))

    agent = Agent(directory)
    agent.log_to_stderr = False
    agent.start()

    record = projects.find_by_path(repo)
    assert record is not None
    config = json.loads(config_path.read_text())
    assert config["project_id"] == record["slug"]
    assert config["project_scope"] == record["scope"]
    saved = json.loads(info_path.read_text())
    assert saved["project_id"] == record["slug"]
    assert saved["project_scope"] == record["scope"]
    store = memory.MemoryStore(vault)
    assert store.get_entry(global_entry["id"])["scope"] == "global"
    assert store.list_entries(scope=record["scope"], scope_only=True)["total"] == 0
    store.close()


def test_explicit_home_keeps_metadata_and_knowledge_outside_repo(repo, tmp_path):
    home = tmp_path / "custom-home"
    record = projects.create("Custom", repo, home=home)
    assert record["slug"] == "custom"
    assert record["instructions_path"].startswith(str(home))
    assert record["knowledge_path"].startswith(str(home))
    projects.write_knowledge(record, "guide.md", "custom", home=home)
    assert projects.read_knowledge(record, "guide.md", home=home) == "custom"
    assert projects.get("custom", home=home)["path"] == str(repo.resolve())
    assert not (repo / "instructions.md").exists()
    assert not (repo / "knowledge").exists()


def test_project_context_is_shared_by_threads_but_not_other_projects(repo, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    alpha = projects.create("Alpha", repo, instructions="Alpha rule: always test.")
    beta = projects.create("Beta", other, instructions="Beta rule: never test.")
    projects.write_knowledge(alpha, "guide.md", "# Alpha guide\nUse the alpha path.\n")
    projects.write_knowledge(beta, "secret.md", "# Beta secret\nOnly beta.\n")

    alpha_context = session.context_block(repo, project_id=alpha["slug"])
    assert "Alpha rule" in alpha_context and "guide.md" in alpha_context
    assert "Beta rule" not in alpha_context and "secret.md" not in alpha_context
    beta_context = session.context_block(other, project_id=beta["slug"])
    assert "Beta rule" in beta_context and "secret.md" in beta_context
    assert "Alpha rule" not in beta_context and "guide.md" not in beta_context

    one = session.create(repo, interactive=True)
    two = session.create(repo, interactive=True)
    assert one != two
    assert json.loads((one / "config.json").read_text())["project_scope"] == "project:alpha"
    assert json.loads((two / "config.json").read_text())["project_scope"] == "project:alpha"
    # Knowledge is shared by reference, not copied into each session.
    assert not list(one.glob("knowledge/**/*"))
    assert projects.read_knowledge(alpha, "guide.md") == "# Alpha guide\nUse the alpha path.\n"


def test_knowledge_and_instructions_reject_traversal_and_symlinks(repo, tmp_path):
    record = projects.create("Safe", repo)
    for bad in ("../escape.md", "/absolute.md", "a/../../b.md", "a\\b.md", "../" + "x" * 10):
        with pytest.raises(projects.ProjectError):
            projects.write_knowledge(record, bad, "nope")
        with pytest.raises(projects.ProjectError):
            projects.read_knowledge(record, bad)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_text("secret", encoding="utf-8")
    link = Path(projects.knowledge_dir(record)) / "link"
    link.symlink_to(outside, target_is_directory=True)
    with pytest.raises(projects.ProjectError):
        projects.write_knowledge(record, "link/secret.md", "overwrite")
    assert (outside / "secret.md").read_text() == "secret"
    assert projects.list_knowledge(record) == []

    real = tmp_path / "real-instructions.md"
    real.write_text("outside", encoding="utf-8")
    instructions = Path(record["instructions_path"])
    instructions.unlink()
    instructions.symlink_to(real)
    with pytest.raises(projects.ProjectError):
        projects.read_instructions(record)
    with pytest.raises(projects.ProjectError):
        projects.write_instructions(record, "overwrite")
    assert real.read_text() == "outside"


def test_project_api_threads_and_memory_panel(client, repo, tmp_path):
    status, made = client.request("/api/projects", {"name": "Demo", "path": str(repo),
                                                    "instructions": "Follow the house rules."})
    assert status == 200, made
    slug = made["slug"]
    assert made["scope"] == f"project:{slug}"
    assert (Path(made["instructions_path"]).read_text()) == "Follow the house rules."
    status, listing = client.request("/api/projects")
    assert status == 200
    assert [p["slug"] for p in listing["projects"]] == [slug]
    assert listing["projects"][0]["threads"] == 0

    assert client.request("/api/trust", {"cwd": str(repo), "trusted": True})[0] == 200
    status, first = client.request("/api/sessions", {"project_id": slug})
    assert status == 200, first
    status, second = client.request("/api/sessions", {"project_id": slug})
    assert status == 200, second
    assert first["id"] != second["id"]
    one = session.sessions_dir() / first["id"]
    two = session.sessions_dir() / second["id"]
    assert json.loads((one / "config.json").read_text())["project_scope"] == f"project:{slug}"
    assert json.loads((two / "session.json").read_text())["project_id"] == slug
    assert json.loads((one / "config.json").read_text())["project_id"] == slug
    assert (one / "transcript.json").resolve() != (two / "transcript.json").resolve()

    status, listing = client.request("/api/projects")
    assert listing["projects"][0]["threads"] == 2
    status, renamed = client.request("/api/projects/update", {"id": slug, "name": "Renamed",
                                                               "instructions": "New rules."})
    assert status == 200 and renamed["scope"] == f"project:{slug}"
    status, record = client.request(f"/api/projects/{slug}")
    assert record["project"]["name"] == "Renamed"
    assert record["instructions"] == "New rules."

    status, state = client.request(f"/api/workbench/memory?session={first['id']}")
    assert status == 200, state
    assert state["scope"] == f"project:{slug}"
    assert state["instructions"]["content"] == "New rules."
    assert state["project"]["slug"] == slug

    assert client.request("/api/workbench/memory", {"session": first["id"], "target": "core",
                                                     "content": "# Core\nShared."})[0] == 200
    status, written = client.request("/api/workbench/memory", {
        "session": first["id"], "target": "entry", "name": "House rule",
        "content": "Use tests.", "keywords": ["tests"]})
    assert status == 200, written
    assert client.request("/api/workbench/memory", {
        "session": first["id"], "target": "knowledge", "path": "notes.md",
        "content": "# Notes\nFor every thread."})[0] == 200
    assert client.request("/api/workbench/memory", {
        "session": first["id"], "target": "instructions", "content": "Panel rules."})[0] == 200

    store = client.hub.controller(first["id"]).agent.memory_store()
    assert store.get_core()["content"] == "# Core\nShared."
    assert store.core_history()[0]["actor"] == "user"
    entry = store.get_entry(written["id"])
    assert entry["scope"] == f"project:{slug}"
    assert store.entry_history(entry["id"])[0]["actor"] == "user"
    assert Path(store.vault.root_dir, "core.md").read_text() == "# Core\nShared."
    assert Path(store.vault.root_dir, "entries", "House rule.md").is_file()
    assert projects.read_instructions(projects.get(slug)) == "Panel rules."
    assert projects.read_knowledge(projects.get(slug), "notes.md") == "# Notes\nFor every thread."
    history = projects.history(projects.get(slug))
    assert any(item["actor"] == "user" and item["path"] == "instructions.md" for item in history)
    assert any(item["actor"] == "user" and item["path"] == "notes.md" for item in history)

    status, panel = client.request(f"/api/workbench/memory?session={first['id']}")
    assert status == 200
    assert [e["name"] for e in panel["entries"]] == ["House rule"]
    assert [k["path"] for k in panel["knowledge"]] == ["notes.md"]
    assert panel["core"]["content"] == "# Core\nShared."

    status, shared = client.request("/api/workbench/memory", {
        "session": first["id"], "target": "entry", "name": "Shared fact",
        "content": "Everywhere.", "scope": "global"})
    assert status == 200, shared
    status, panel = client.request(f"/api/workbench/memory?session={first['id']}")
    assert status == 200
    assert [e["name"] for e in panel["project_entries"]] == ["House rule"]
    assert [e["name"] for e in panel["global_entries"]] == ["Shared fact"]
    assert {e["name"] for e in panel["entries"]} == {"House rule", "Shared fact"}
    status, edited = client.request("/api/workbench/memory", {
        "session": first["id"], "target": "entry", "id": shared["id"],
        "name": "Shared fact", "content": "Edited everywhere.", "scope": "global"})
    assert status == 200, edited
    assert store.get_entry(shared["id"])["content"] == "Edited everywhere."


def test_no_project_memory_panel_defaults_new_entries_to_global(client):
    status, made = client.request("/api/sessions", {"project": None})
    assert status == 200, made
    sid = made["id"]
    state = client.request(f"/api/workbench/memory?session={sid}")[1]
    assert state["scope"] == "global" and state["project"] is None
    assert state["project_entries"] == [] and state["global_entries"] == []
    status, written = client.request("/api/workbench/memory", {
        "session": sid, "target": "entry", "name": "Global note", "content": "No project."})
    assert status == 200, written
    state = client.request(f"/api/workbench/memory?session={sid}")[1]
    assert [entry["name"] for entry in state["project_entries"]] == []
    assert [entry["name"] for entry in state["global_entries"]] == ["Global note"]


def test_other_project_entries_are_not_visible_in_memory_panel(client, repo, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    alpha = projects.create("Alpha", repo)
    beta = projects.create("Beta", other)
    assert client.request("/api/trust", {"cwd": str(repo), "trusted": True})[0] == 200
    assert client.request("/api/trust", {"cwd": str(other), "trusted": True})[0] == 200
    one = client.request("/api/sessions", {"project_id": alpha["slug"]})[1]["id"]
    two = client.request("/api/sessions", {"project_id": beta["slug"]})[1]["id"]
    assert client.request("/api/workbench/memory", {"session": one, "target": "entry", "name": "Alpha only",
                                                     "content": "alpha", "scope": alpha["scope"]})[0] == 200
    assert client.request("/api/workbench/memory", {"session": two, "target": "entry", "name": "Beta only",
                                                     "content": "beta", "scope": beta["scope"]})[0] == 200
    first = client.request(f"/api/workbench/memory?session={one}")[1]
    second = client.request(f"/api/workbench/memory?session={two}")[1]
    assert [e["name"] for e in first["entries"]] == ["Alpha only"]
    assert [e["name"] for e in second["entries"]] == ["Beta only"]
    # Global core is shared, while a different project's scoped entries stay out.
    assert client.request("/api/workbench/memory", {"session": one, "target": "core",
                                                     "content": "shared core"})[0] == 200
    assert client.request(f"/api/workbench/memory?session={two}")[1]["core"]["content"] == "shared core"


def test_memory_panel_requires_session_and_validates_scope(client, repo):
    assert client.request("/api/trust", {"cwd": str(repo), "trusted": True})[0] == 200
    record = projects.create("Scoped", repo)
    sid = client.request("/api/sessions", {"project_id": record["slug"]})[1]["id"]
    assert client.request("/api/workbench/memory?session=missing")[0] == 404
    status, error = client.request("/api/workbench/memory", {"session": sid, "target": "entry",
                                                              "name": "Wrong", "content": "x",
                                                              "scope": "project:someone-else"})
    assert status == 400
    assert "scope" in error["error"]
    assert client.request("/api/workbench/memory", {"session": sid, "target": "entry",
                                                     "id": "missing", "content": "x"})[0] == 404
    status, made = client.request("/api/workbench/memory", {
        "session": sid, "target": "entry", "name": "Mine", "content": "v1",
        "scope": record["scope"]})
    assert status == 200, made
    status, error = client.request("/api/workbench/memory", {
        "session": sid, "target": "entry", "id": made["id"], "content": "v2",
        "scope": "project:someone-else"})
    assert status == 400
    assert "scope" in error["error"]
    entry = client.hub.controller(sid).agent.memory_store().get_entry(made["id"])
    assert entry["scope"] == record["scope"]
    assert entry["content"] == "v1"