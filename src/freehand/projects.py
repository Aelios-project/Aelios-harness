"""Claude-Projects-style workspaces: a folder, its instructions and shared knowledge.

Project metadata lives under $FREEHAND_HOME/projects/<slug>/, outside the repository it describes. The slug is
chosen once, when the project is created, and is the only source of the memory scope project:<slug>; renaming the
project never changes its scope or moves its files.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Iterator

from freehand.runtime import auth

try:
    import fcntl
except ImportError:                                     # Windows: the process-local lock still serializes callers
    fcntl = None  # type: ignore[assignment]

SLUG_MAX = 48
NAME_MAX = 200
MAX_INSTRUCTIONS = 100_000          # characters
MAX_KNOWLEDGE_FILE = 1_000_000       # bytes
MAX_KNOWLEDGE_FILES = 200
MAX_KNOWLEDGE_INDEX = 20_000         # characters of the index injected into a first turn
_SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,47}")


class ProjectError(ValueError):
    """A project operation refused with a message the person can act on."""


def _home(home: Path | str | None = None) -> Path:
    return Path(home) if home is not None else auth.home()


def projects_dir(home: Path | str | None = None) -> Path:
    return _home(home) / "projects"


def scope_for(slug: str) -> str:
    return f"project:{slug}"


def slugify(value: str) -> str:
    """A safe, stable slug: lowercase ASCII words joined by dashes, bounded in length."""
    text = re.sub(r"[^a-z0-9]+", "-", str(value or "").lower()).strip("-")
    text = re.sub(r"-{2,}", "-", text)[:SLUG_MAX].strip("-")
    return text or "project"


def _checked_slug(slug: Any) -> str:
    value = str(slug or "")
    if not _SLUG.fullmatch(value):
        raise ProjectError("Invalid project id.")
    return value


def _root(home: Path | str | None = None, create: bool = False) -> Path:
    root = projects_dir(home)
    if create:
        root.mkdir(parents=True, exist_ok=True)
    return root.resolve()


_PROCESS_LOCK = threading.RLock()


@contextlib.contextmanager
def _projects_lock(home: Path | str | None = None) -> Iterator[None]:
    """Serialize project creation across threads and local processes, so one folder gets one record."""
    root = _root(home, create=True)
    with _PROCESS_LOCK:
        with (root / ".lock").open("a+") as stream:
            if fcntl is not None:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                if fcntl is not None:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def project_dir(slug: str, home: Path | str | None = None) -> Path:
    """The project's own folder, refusing anything that escapes the projects directory."""
    root = _root(home)
    path = root / _checked_slug(slug)
    if path.is_symlink():
        raise ProjectError("A project folder cannot be a symbolic link.")
    resolved = path.resolve()
    if resolved.parent != root:
        raise ProjectError("That project folder is outside the projects directory.")
    return resolved


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    try:
        temporary.write_text(content, encoding="utf-8")
        try:
            temporary.chmod(0o600)
        except OSError:
            pass
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _public(record: dict[str, Any], home: Path | str | None = None) -> dict[str, Any]:
    slug = record["slug"]
    return {**record, "id": slug, "project_id": slug, "scope": scope_for(slug),
            "instructions_path": str(project_dir(slug, home) / "instructions.md"),
            "knowledge_path": str(project_dir(slug, home) / "knowledge")}


def _record(directory: Path) -> dict[str, Any] | None:
    if directory.is_symlink() or not directory.is_dir():
        return None
    meta = directory / "project.json"
    if meta.is_symlink() or not meta.is_file():
        return None
    data = _read_json(meta)
    slug = data.get("slug")
    if not isinstance(slug, str) or slug != directory.name or not _SLUG.fullmatch(slug):
        return None
    path = data.get("path")
    if not isinstance(path, str) or not path:
        return None
    name = data.get("name")
    if not isinstance(name, str) or not name.strip():
        name = slug
    created = data.get("created")
    return {"slug": slug, "name": name.strip(), "path": path,
            "created": created if isinstance(created, str) else "", "scope": scope_for(slug)}


def get(project_id: str, home: Path | str | None = None) -> dict[str, Any] | None:
    try:
        directory = project_dir(project_id, home)
    except ProjectError:
        return None
    record = _record(directory)
    return _public(record, home) if record else None


def list_projects(home: Path | str | None = None) -> list[dict[str, Any]]:
    root = _root(home)
    if not root.is_dir():
        return []
    found = []
    for directory in sorted(root.iterdir(), key=lambda p: p.name):
        record = _record(directory)
        if record:
            found.append(_public(record, home))
    return found


def find_by_path(path: Path | str, home: Path | str | None = None) -> dict[str, Any] | None:
    """The project that owns the canonical folder *path*, if one exists."""
    try:
        wanted = str(Path(path).expanduser().resolve())
    except (OSError, RuntimeError, TypeError):
        return None
    for record in list_projects(home):
        if record["path"] == wanted:
            return record
    return None


def ensure_for_path(path: Path | str, home: Path | str | None = None) -> dict[str, Any] | None:
    """The Project for *path*, created from the folder when it has no record yet.

    A missing or non-directory path does not get a new record. Existing records are reused, and the creation lock keeps
    two sessions started together in one folder from making duplicate records.
    """
    try:
        folder = Path(path).expanduser().resolve()
    except (OSError, RuntimeError, TypeError):
        return None
    with _projects_lock(home):
        existing = find_by_path(folder, home)
        if existing:
            return existing
        if not folder.is_dir():
            return None
        name = folder.name.strip()[:NAME_MAX].strip() or "Project"
        try:
            return create(name, folder, home=home)
        except ProjectError:
            # Another creator may not use the lock (or an older one may have raced us): reuse its record.
            existing = find_by_path(folder, home)
            if existing:
                return existing
            raise


def create(name: str, path: Path | str, *, slug: str | None = None,
           instructions: str | None = None, home: Path | str | None = None) -> dict[str, Any]:
    """Create a project record, its instructions.md and knowledge/. One project per canonical folder.

    The usual call is create(name, path). A path-first positional call is accepted too, since sessions use that
    order.
    """
    if isinstance(name, (Path, os.PathLike)) and not isinstance(path, (Path, os.PathLike)):
        name, path = path, name
    elif (isinstance(name, str) and isinstance(path, str) and Path(name).is_dir()
          and not Path(path).is_dir()):
        name, path = path, name
    if not isinstance(name, str) or not name.strip():
        raise ProjectError("Give the project a name.")
    if len(name.strip()) > NAME_MAX:
        raise ProjectError(f"A project name is at most {NAME_MAX} characters.")
    if not isinstance(path, (str, os.PathLike)) or not str(path).strip():
        raise ProjectError("Choose a project folder.")
    folder = Path(path).expanduser()
    if not folder.is_dir():
        raise ProjectError("That project folder does not exist.")
    folder = folder.resolve()
    if find_by_path(folder, home):
        raise ProjectError("This folder is already a project.")
    base = slugify(slug or name)
    existing = {record["slug"].casefold() for record in list_projects(home)}
    root = _root(home, create=True)
    candidate = base
    number = 2
    while candidate.casefold() in existing or (root / candidate).exists():
        suffix = f"-{number}"
        candidate = f"{base[:SLUG_MAX - len(suffix)]}{suffix}"
        number += 1
    text = "" if instructions is None else instructions
    if not isinstance(text, str) or len(text) > MAX_INSTRUCTIONS:
        raise ProjectError(f"Project instructions are at most {MAX_INSTRUCTIONS} characters.")
    directory = root / candidate
    directory.mkdir(parents=True, exist_ok=False)
    (directory / "knowledge").mkdir()
    record = {"slug": candidate, "name": name.strip(), "path": str(folder),
              "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "scope": scope_for(candidate)}
    _atomic_write(directory / "project.json", json.dumps(record, ensure_ascii=False, indent=1) + "\n")
    _atomic_write(directory / "instructions.md", text)
    return _public(record, home)


def update(project_id: str, *, name: str | None = None, instructions: str | None = None,
           home: Path | str | None = None) -> dict[str, Any]:
    """Rename the display name and/or replace instructions. The slug and path never change."""
    record = get(project_id, home)
    if record is None:
        raise ProjectError("No such project.")
    directory = project_dir(record["slug"], home)
    if name is not None:
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > NAME_MAX:
            raise ProjectError(f"A project name is 1 to {NAME_MAX} characters.")
        record["name"] = name.strip()
    stored = {key: record[key] for key in ("slug", "name", "path", "created", "scope")}
    _atomic_write(directory / "project.json", json.dumps(stored, ensure_ascii=False, indent=1) + "\n")
    if instructions is not None:
        write_instructions(record, instructions, home)
    return _public(_record(directory) or record, home)


def instructions_path(record: dict[str, Any], home: Path | str | None = None) -> Path:
    path = project_dir(record["slug"], home) / "instructions.md"
    if path.is_symlink():
        raise ProjectError("The instructions file cannot be a symbolic link.")
    return path


def read_instructions(record: dict[str, Any], home: Path | str | None = None) -> str:
    path = instructions_path(record, home)
    try:
        if not path.exists():
            return ""
        if not path.is_file() or path.stat().st_size > MAX_INSTRUCTIONS * 4:
            raise ProjectError("The instructions file is too large to read.")
        return path.read_text(encoding="utf-8")
    except OSError:
        raise ProjectError("The instructions file could not be read.") from None


def write_instructions(record: dict[str, Any], text: str, home: Path | str | None = None) -> None:
    if not isinstance(text, str) or len(text) > MAX_INSTRUCTIONS:
        raise ProjectError(f"Project instructions are at most {MAX_INSTRUCTIONS} characters.")
    directory = project_dir(record["slug"], home)
    path = directory / "instructions.md"
    if path.is_symlink():
        raise ProjectError("The instructions file cannot be a symbolic link.")
    _atomic_write(path, text)
    record_history(record, "write", "instructions.md", home=home)


def knowledge_dir(record: dict[str, Any], home: Path | str | None = None) -> Path:
    path = project_dir(record["slug"], home) / "knowledge"
    if path.is_symlink():
        raise ProjectError("The knowledge folder cannot be a symbolic link.")
    path.mkdir(parents=True, exist_ok=True)
    resolved = path.resolve()
    if project_dir(record["slug"], home) not in resolved.parents:
        raise ProjectError("The knowledge folder is outside the project.")
    return resolved


def _relative(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ProjectError("Choose a knowledge file.")
    if len(raw) > 500 or any(ord(c) < 32 for c in raw) or "\\" in raw or raw.startswith(("/", "~")):
        raise ProjectError("Invalid knowledge path.")
    parts = raw.split("/")
    if any(part in ("", ".", "..") or len(part) > 200 for part in parts):
        raise ProjectError("Invalid knowledge path.")
    return "/".join(parts)


def _knowledge_path(record: dict[str, Any], raw: Any, home: Path | str | None = None) -> Path:
    relative = _relative(raw)
    base = knowledge_dir(record, home)
    target = (base / relative).resolve()
    if target == base or base not in target.parents:
        raise ProjectError("That knowledge path is outside the project.")
    return target


def _description(data: bytes) -> tuple[bool, str]:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return False, ""
    if "\x00" in text:
        return False, ""
    for line in text.splitlines():
        line = line.strip().lstrip("#").strip()
        if line:
            return True, line[:160]
    return True, ""


def _knowledge_row(base: Path, path: Path) -> dict[str, Any]:
    stat = path.stat()
    row: dict[str, Any] = {"path": path.relative_to(base).as_posix(), "bytes": stat.st_size,
                           "modified": stat.st_mtime, "text": False, "description": ""}
    if stat.st_size <= MAX_KNOWLEDGE_FILE:
        try:
            with path.open("rb") as stream:
                text, description = _description(stream.read(8192))
            row.update(text=text, description=description)
        except OSError:
            pass
    return row


def list_knowledge(record: dict[str, Any], home: Path | str | None = None) -> list[dict[str, Any]]:
    base = knowledge_dir(record, home)
    rows = []
    for folder, directories, files in os.walk(base, followlinks=False):
        directories[:] = sorted(d for d in directories if not (Path(folder) / d).is_symlink())
        for name in sorted(files):
            path = Path(folder) / name
            if path.is_symlink() or not path.is_file():
                continue
            rows.append(_knowledge_row(base, path))
            if len(rows) >= MAX_KNOWLEDGE_FILES:
                return rows
    return rows


def read_knowledge(record: dict[str, Any], relative: Any, home: Path | str | None = None) -> str:
    path = _knowledge_path(record, relative, home)
    if path.is_symlink() or not path.is_file():
        raise ProjectError("That knowledge file does not exist.")
    if path.stat().st_size > MAX_KNOWLEDGE_FILE:
        raise ProjectError("That knowledge file is too large to edit here.")
    data = path.read_bytes()
    text, description = _description(data)
    if not text:
        raise ProjectError("Only UTF-8 text knowledge files can be edited here.")
    return data.decode("utf-8")


def write_knowledge(record: dict[str, Any], relative: Any, text: Any,
                    home: Path | str | None = None) -> dict[str, Any]:
    if not isinstance(text, str):
        raise ProjectError("Knowledge content must be text.")
    if len(text.encode("utf-8")) > MAX_KNOWLEDGE_FILE:
        raise ProjectError("That knowledge file is too large.")
    path = _knowledge_path(record, relative, home)
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ProjectError("That knowledge path is not a regular file.")
    path.parent.mkdir(parents=True, exist_ok=True)
    # Re-check after creating parents: an ancestor symlink must not have redirected the write.
    checked = _knowledge_path(record, relative, home)
    if checked != path:
        raise ProjectError("That knowledge path is outside the project.")
    _atomic_write(path, text)
    record_history(record, "write", _relative(relative), home=home)
    return _knowledge_row(knowledge_dir(record, home), path)


def record_history(record: dict[str, Any], action: str, path: str, actor: str = "user",
                   home: Path | str | None = None) -> None:
    """A small append-only audit trail for human edits to instructions and knowledge."""
    target = project_dir(record["slug"], home) / "history.jsonl"
    if target.is_symlink():
        raise ProjectError("The project history cannot be a symbolic link.")
    line = json.dumps({"time": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "actor": actor,
                       "action": action, "path": path}, ensure_ascii=False)
    with target.open("a", encoding="utf-8") as stream:
        stream.write(line + "\n")
    try:
        target.chmod(0o600)
    except OSError:
        pass


def history(record: dict[str, Any], limit: int = 100, home: Path | str | None = None) -> list[dict[str, Any]]:
    target = project_dir(record["slug"], home) / "history.jsonl"
    if target.is_symlink() or not target.is_file():
        return []
    try:
        lines = target.read_text(encoding="utf-8").splitlines()[-max(1, min(limit, 1000)):]
    except OSError:
        return []
    found = []
    for line in lines:
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            found.append(value)
    return found


def knowledge_index(record: dict[str, Any], limit: int = MAX_KNOWLEDGE_INDEX,
                    home: Path | str | None = None) -> str:
    """A bounded text index for context_block: paths, sizes and first-line descriptions."""
    found = list_knowledge(record, home)
    rows = []
    used = 0
    for index, item in enumerate(found):
        line = f"- {item['path']} ({item['bytes']} bytes)"
        if item["description"]:
            line += f": {item['description']}"
        if used + len(line) + 1 > limit:
            rows.append(f"- … {len(found) - index} more file(s) in knowledge/")
            break
        rows.append(line)
        used += len(line) + 1
    return "\n".join(rows)


def context_section(record: dict[str, Any], max_chars: int = MAX_KNOWLEDGE_INDEX,
                    home: Path | str | None = None) -> str:
    """The project's always-on instructions plus a bounded knowledge index, for the first turn."""
    parts = [f'<project name="{record["name"]}" scope="{scope_for(record["slug"])}">']
    instructions = read_instructions(record, home).strip()
    if instructions:
        if len(instructions) > max_chars:
            instructions = instructions[:max_chars] + "\n…[truncated project instructions]"
        parts.append(f'<project_instructions path="{instructions_path(record, home)}">\n{instructions}\n'
                     '</project_instructions>')
    index = knowledge_index(record, home=home)
    if index:
        parts.append(f'<project_knowledge path="{knowledge_dir(record, home)}">\n{index}\n</project_knowledge>')
    parts.append("</project>")
    return "\n".join(parts)


# Short aliases used by callers that prefer the older-style names.
list = list_projects
read = get
get_by_path = find_by_path
create_project = create
update_project = update
list_all = list_projects