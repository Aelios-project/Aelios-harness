"""Native grep backed by the sift-light stdio MCP server.

The model sees one small grep schema, not sift-light's full tool surface. Only ordinary exact search is used: no
mode is sent, so no embedding model, concept/hybrid search, semantic judge or media index is loaded. A search names
one pattern, at most one path and optional file filters; scope is always "strict" so a zero-result path never
silently expands to a parent directory. A cursor continuation sends only the cursor.

The MCP client lives in freehand.mcp, which is imported lazily here: the runtime-only/container copy of this module
stays standard-library-only and importable on Python 3.9 without the full Freehand package. One client per workdir
is reused for the life of the process and closed at exit.
"""
from __future__ import annotations

import atexit
import os
import re
import shutil
import subprocess
import threading
from typing import Any

DEFAULTS = {"enabled": True, "package": "sift-light@1.1.2-2", "timeout_s": 120}
TOOL_NAME = "sift-light"
NODE_MINIMUM = (22, 19)

_clients: dict[str, Any] = {}
_locks: dict[str, threading.Lock] = {}
_guard = threading.Lock()


class GrepError(Exception):
    """Why a grep request cannot be sent."""


def settings(cfg: Any) -> dict[str, Any]:
    """The grep section of a config, with defaults. A bare false is accepted as a convenient disable."""
    raw = cfg.get("grep") if isinstance(cfg, dict) else None
    if raw is False:
        raw = {"enabled": False}
    elif not isinstance(raw, dict):
        raw = {}
    return {**DEFAULTS, **raw}


def payload(args: dict[str, Any]) -> dict[str, Any]:
    """Map the model's grep arguments to one sift-light request.

    A cursor is a continuation of a retained snapshot: it travels alone. A new search always pins scope=strict and
    omits fields the model did not provide.
    """
    cursor = args.get("cursor")
    if cursor is not None:
        if not isinstance(cursor, str) or not cursor:
            raise GrepError("cursor must be a non-empty string")
        return {"cursor": cursor}
    pattern = args.get("pattern")
    if not isinstance(pattern, str) or not pattern:
        raise GrepError("pattern must be a non-empty string")
    request: dict[str, Any] = {"pattern": pattern, "scope": "strict"}
    for key in ("path", "glob", "literal"):
        value = args.get(key)
        if value is not None:
            request[key] = value
    ignore_case = args.get("ignore_case")
    if ignore_case is not None:
        request["ignoreCase"] = ignore_case
    for key in ("context", "limit"):
        value = args.get(key)
        if value is not None:
            request[key] = value
    return request


def bounded(text: str, limit: int) -> str:
    """The whole text when it fits *limit*, otherwise a middle-truncated copy that is never longer than it."""
    if limit <= 0 or len(text) <= limit:
        return text
    marker = "\n…[output truncated]…\n"
    if limit <= len(marker) + 2:
        return text[:limit]
    head = (limit - len(marker)) // 2
    tail = limit - len(marker) - head
    return text[:head] + marker + text[len(text) - tail:]


def search(args: dict[str, Any], cfg: Any, workdir: Any) -> str:
    """Run one grep and return text for the model. Every failure is a clear tool error, never an exception."""
    opts = settings(cfg)
    if opts.get("enabled") is not True:
        return "grep: disabled by config (grep.enabled is false)"
    try:
        request = payload(args)
    except GrepError as exc:
        return f"grep: {exc}; nothing was searched"
    directory = str(workdir or ".")
    if not os.path.isdir(directory):
        return f"grep: workdir is not a directory: {directory}"
    problem = _node_problem()
    if problem:
        return problem
    try:
        from freehand import mcp
    except Exception as exc:  # noqa: BLE001 - runtime-only containers do not ship the full package
        return (f"grep: sift-light needs the full Freehand package, but freehand.mcp could not be imported "
                f"({exc.__class__.__name__}: {exc})")
    package = str(opts.get("package") or DEFAULTS["package"])
    try:
        timeout = float(opts.get("timeout_s") or DEFAULTS["timeout_s"])
    except (TypeError, ValueError):
        return f"grep: invalid grep.timeout_s in config: {opts.get('timeout_s')!r}"
    key = os.path.abspath(directory)
    with _guard:
        lock = _locks.get(key)
        if lock is None:
            lock = _locks[key] = threading.Lock()
    client = None
    with lock:
        try:
            client = _clients.get(key)
            if client is None:
                client = _start(mcp, directory, package, timeout)
                _clients[key] = client
            result = client.call(TOOL_NAME, request)
        except Exception as exc:  # noqa: BLE001 - a search failure is the model's to see, not a crash
            if client is not None:
                _drop(key, client)
            mcp_error = getattr(mcp, "McpError", None)
            if mcp_error is not None and isinstance(exc, mcp_error):
                return f"grep: sift-light MCP error: {exc}"
            return f"grep: sift-light failed ({exc.__class__.__name__}: {exc})"
    try:
        text = mcp.result_text(result)
    except Exception as exc:  # noqa: BLE001 - a malformed result must not take down the turn
        _drop(key, client)
        return f"grep: could not read the sift-light result ({exc.__class__.__name__}: {exc})"
    if isinstance(result, dict) and result.get("isError"):
        return f"grep: sift-light error: {text or result}"
    limit = _output_limit(cfg)
    return bounded(text, limit)


def _output_limit(cfg: Any) -> int:
    try:
        return int(cfg.get("tool_output_max_chars") or 40000)
    except (AttributeError, TypeError, ValueError):
        return 40000


def _node_problem() -> str | None:
    node = shutil.which("node")
    if not node:
        return ("grep: Node.js 22.19+ (node and npx) is required for sift-light, but `node` was not found on PATH; "
                "install Node.js or disable grep in config.json")
    if not shutil.which("npx"):
        return ("grep: npx is required for sift-light, but it was not found on PATH; "
                "install Node.js 22.19+ or disable grep in config.json")
    try:
        done = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"grep: could not run `node --version` ({exc}); Node.js 22.19+ is required for sift-light"
    match = re.match(r"v?(\d+)\.(\d+)", (done.stdout or "").strip())
    if not match:
        return (f"grep: could not read the Node.js version from {(done.stdout or '').strip()[:50]!r}; "
                "sift-light requires Node.js 22.19+")
    version = (int(match.group(1)), int(match.group(2)))
    if version < NODE_MINIMUM:
        found = (done.stdout or "").strip()
        return f"grep: sift-light requires Node.js 22.19+ (found {found}); upgrade Node.js or disable grep"
    return None


def _start(mcp: Any, workdir: str, package: str, timeout: float) -> Any:
    spec = {
        "command": "npx",
        "args": ["-y", "--package", package, "sift-light-mcp", "--stdio"],
        "cwd": workdir,
        "env": {"SIFT_LIGHT_MCP_OUTPUT_MODE": "model", "SIFT_LIGHT_MCP_CWD": workdir},
    }
    client = mcp.Client("sift-light", spec, timeout=timeout)
    try:
        client.__enter__()
    except BaseException:
        try:
            client.__exit__(None, None, None)
        except Exception:  # noqa: BLE001
            pass
        raise
    return client


def _drop(key: str, client: Any) -> None:
    with _guard:
        if _clients.get(key) is client:
            _clients.pop(key, None)
    _close(client)


def _close(client: Any) -> None:
    try:
        client.__exit__(None, None, None)
    except Exception:  # noqa: BLE001
        try:
            client.transport.close()
        except Exception:  # noqa: BLE001
            pass


def close_all() -> None:
    """Close every cached client. Also registered with atexit for normal interpreter shutdown."""
    with _guard:
        clients = list(_clients.values())
        _clients.clear()
        _locks.clear()
    for client in clients:
        _close(client)


atexit.register(close_all)