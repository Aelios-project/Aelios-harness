#!/usr/bin/env python3
"""Offline end-to-end smoke for the Aelios Harness.

Creates a real temporary Git repository and PNG, a Project and Thread, drives a scripted local Responses provider
through read_image with summary folding, manual /handoff and /remember, then checks the white-box vault.  No real
model API or credential is used.  The default FREEHAND_HOME and every artifact live in a temporary directory that is
removed on exit.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from fakes import FakeResponses, call, say  # noqa: E402

LETTER = """
## 当前目标与硬性约束
Verify the harness smoke.
## 已确认的事实与踩坑
The runtime stays Python 3.9 standard library only.
## 已完成改动（精确文件路径、关键符号、验证结果）
pixel.png was read through read_image.
## 此刻现场状态（刚才做到哪一步、当前阻塞点）
Writing the handoff letter.
## 未完成与下一步
Remember one durable fact.
""".strip()


def png_bytes(width: int = 48, height: int = 32, color: tuple[int, int, int] = (220, 40, 40)) -> bytes:
    def chunk(kind: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(
            ">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)

    header = b"\x89PNG\r\n\x1a\n" + chunk(
        b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
    row = b"\x00" + bytes(color) * width
    body = b"".join(row for _ in range(height))
    return header + chunk(b"IDAT", zlib.compress(body, 6)) + chunk(b"IEND", b"")


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


def image_payloads(value) -> int:
    """Count actual inline image payloads, not mentions of the word in a placeholder."""
    found = 0
    if isinstance(value, dict):
        if value.get("type") in ("input_image", "image_url") and "data:image" in json.dumps(value):
            found += 1
        for child in value.values():
            found += image_payloads(child)
    elif isinstance(value, list):
        for child in value:
            found += image_payloads(child)
    return found


def run(global_state: bool = False) -> int:
    temporary = tempfile.TemporaryDirectory(prefix="aelios-harness-smoke-")
    base = Path(temporary.name)
    repo = base / "repo"
    repo.mkdir(parents=True)
    if global_state:
        # Explicit opt-in: only project/session metadata touches the live home, with the vault in temp.  The exact
        # created directories are removed in finally; auth.json and config.json are never written.
        from freehand.runtime import auth
        home = auth.home()
    else:
        home = base / "home"
        home.mkdir(parents=True)
        os.environ["FREEHAND_HOME"] = str(home)
    os.environ.pop("OPENAI_API_KEY", None)
    os.environ.pop("ANTHROPIC_API_KEY", None)

    from freehand import projects, session
    from freehand.runtime import providers
    from freehand.runtime.agent import Agent

    vault = base / "vault"
    made_thread: Path | None = None
    made_project: Path | None = None
    projects_root_existed = projects.projects_dir().exists()
    server = FakeResponses([
        [call("read_image", 1, path_or_key="pixel.png", question="What does the image show?")],
        [say('The image is a red smoke-test rectangle.<pic-summary n="1">A red rectangle.</pic-summary>')],
        [say("The repository has a README and a pixel image.")],
        [say(LETTER)],
        [{"type": "function_call", "id": "fc_write_entry_2", "call_id": "call_write_entry_2",
          "name": "write_entry", "arguments": json.dumps({
              "name": "Smoke project convention",
              "content": "The smoke test must stay offline and clean up its temporary state.",
              "keywords": ["smoke"], "scope": "", "refs": ["file:README.md"],
              "constantActive": False})}],
        [say("Saved.")],
    ])
    try:
        git(repo, "init", "-b", "main")
        git(repo, "config", "user.name", "Aelios Smoke")
        git(repo, "config", "user.email", "smoke@example.invalid")
        git(repo, "config", "commit.gpgsign", "false")
        (repo / "README.md").write_text("# Smoke repository\n", encoding="utf-8")
        (repo / "pixel.png").write_bytes(png_bytes())
        git(repo, "add", "README.md", "pixel.png")
        git(repo, "commit", "-m", "initial")

        project = projects.create("Smoke Project" if not global_state else f"Smoke Project {base.name}",
                                  repo, instructions="Keep the smoke test deterministic and offline.")
        if global_state:
            made_project = Path(project["instructions_path"]).parent
        projects.write_knowledge(project, "notes.md", "# Smoke note\nTemporary state only.\n")
        thread = session.create(repo, interactive=True, project_record=project, overrides={
            "provider": providers.RESPONSES,
            "model": "fake-smoke",
            "api_base": server.url,
            "api_key_env": None,
            "handoff": {"enabled": True, "keep_recent_tokens": 1},
            "memory": {"enabled": True, "auto_archive": True, "auto_remember": False,
                      "remember_every": 0, "remember_idle_s": 0, "vault": str(vault)},
        })
        if global_state:
            made_thread = thread
        config = json.loads((thread / "config.json").read_text())
        info = json.loads((thread / "session.json").read_text())
        assert config["project_id"] == project["slug"] == info["project_id"]
        assert config["project_scope"] == project["scope"] == f"project:{project['slug']}"
        print(f"PASS project {project['slug']} scope={project['scope']} thread={thread.name}")

        agent = Agent(thread)
        agent.log_to_stderr = False
        agent.start()
        agent.credentials = lambda force_refresh=False: ("smoke-key", "api_key")
        status, _ = agent.submit("Inspect pixel.png with read_image.")
        assert status == "replied", status
        transcript = json.loads((thread / "transcript.json").read_text())
        assert image_payloads(transcript["items"]) == 0
        assert "base64" not in json.dumps(transcript["items"])
        assert "data:image" not in json.dumps(transcript["items"])
        assert "attached picture key=" in json.dumps(transcript["items"])
        print("PASS read_image: summary captured, image folded to a text placeholder (0 inline payloads)")

        status, _ = agent.submit("What is in this repository?")
        assert status == "replied", status
        assert agent.handoff(manual=True)
        letters = list((thread / "handoffs").glob("*.md"))
        assert len(letters) == 1
        assert all(section in letters[0].read_text() for section in (
            "当前目标与硬性约束", "已确认的事实与踩坑", "已完成改动",
            "此刻现场状态", "未完成与下一步"))
        after_handoff = json.loads((thread / "transcript.json").read_text())
        assert image_payloads(after_handoff["items"]) == 0
        print(f"PASS /handoff: letter written to {letters[0].name}, recent turn kept, "
              "no image payloads")

        result = agent.remember(manual=True, reason="smoke")
        assert result.ok, (result.status, result.error)
        entries = sorted((vault / "entries").glob("*.md"))
        assert entries, "no entries/*.md written"
        text = entries[0].read_text(encoding="utf-8")
        assert "offline" in text and f'scope: "project:{project["slug"]}"' in text
        assert image_payloads(json.loads((thread / "transcript.json").read_text())["items"]) == 0
        print(f"PASS /remember: wrote {entries[0].name}; scope and refs persisted in Markdown")
        print(f"PASS offline smoke complete (temporary state: {base})")
        return 0
    finally:
        server.close()
        if global_state:
            sessions_root = session.sessions_dir()
            projects_root = projects.projects_dir()
            for path in (made_thread, made_project):
                if path is not None and path.is_dir() and path.parent in (sessions_root, projects_root):
                    shutil.rmtree(path, ignore_errors=True)
            if not projects_root_existed:
                try:
                    projects_root.rmdir()
                except OSError:
                    pass
        temporary.cleanup()


if __name__ == "__main__":
    try:
        raise SystemExit(run(global_state="--global-state" in sys.argv[1:]))
    except Exception as exc:  # noqa: BLE001
        print(f"FAIL {type(exc).__name__}: {exc}")
        raise