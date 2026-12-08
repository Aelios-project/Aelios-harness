"""Exact, single-occurrence text edits for the native edit tool.

The model names a file, the exact text it expects to find, and the replacement. A replacement happens only when the
old text occurs exactly once in the whole UTF-8 file: zero or multiple occurrences leave the file untouched. There
is no regex, fuzzy matching or replace-all mode. The bytes are written through a temporary file in the same
directory and os.replace, so a failed write cannot leave a half-written file behind; the original mode is kept.

Standard library only, Python 3.9+.
"""
from __future__ import annotations

import os
import stat
import tempfile
from pathlib import Path
from typing import Any


class EditError(Exception):
    """Why an edit could not be made, in words for the model."""


def edit(path: Any, old_string: str, new_string: str) -> dict[str, Any]:
    """Replace the one exact occurrence of *old_string* in *path* with *new_string*.

    Returns a small summary (path, 1-based starting line, line counts). Raises EditError without writing when the
    path is not a regular UTF-8 text file, when old_string is empty, or when it occurs zero or multiple times.
    """
    if not isinstance(old_string, str):
        raise EditError("old_string must be a string")
    if not old_string:
        raise EditError("old_string must not be empty")
    if not isinstance(new_string, str):
        raise EditError("new_string must be a string")
    try:
        target = Path(path)
    except TypeError:
        raise EditError("path must be a file path") from None
    try:
        data = target.read_bytes()
    except FileNotFoundError:
        raise EditError(f"{target}: file not found") from None
    except IsADirectoryError:
        raise EditError(f"{target}: is a directory, not a text file") from None
    except OSError as exc:
        raise EditError(f"{target}: could not be read ({exc})") from None
    if b"\x00" in data:
        raise EditError(f"{target}: binary file; edit only supports UTF-8 text")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise EditError(f"{target}: not valid UTF-8 text ({exc}); binary files are not supported") from None
    occurrences = text.count(old_string)
    if occurrences == 0:
        raise EditError(f"{target}: old_string was not found exactly; the file was not changed")
    if occurrences > 1:
        raise EditError(
            f"{target}: old_string occurs {occurrences} times; it must occur exactly once, "
            "so the file was not changed"
        )
    at = text.index(old_string)
    line = text.count("\n", 0, at) + 1
    updated = (text[:at] + new_string + text[at + len(old_string):]).encode("utf-8")
    try:
        mode = stat.S_IMODE(target.stat().st_mode)
    except OSError as exc:
        raise EditError(f"{target}: could not read its permissions ({exc})") from None
    _atomic_write(target, updated, mode)
    return {
        "path": str(target),
        "line": line,
        "old_lines": old_string.count("\n") + 1,
        "new_lines": new_string.count("\n") + 1,
        "bytes": len(updated),
    }


def _atomic_write(path: Path, data: bytes, mode: int) -> None:
    """Write *data* beside *path* with *mode*, then atomically replace it."""
    directory = path.parent
    fd = -1
    tmp_name = ""
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=".freehand-edit-", suffix=".tmp", dir=str(directory))
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
        tmp_name = ""
    except OSError as exc:
        raise EditError(f"{path}: the edit could not be written ({exc}); the original file is unchanged") from None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_name:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass