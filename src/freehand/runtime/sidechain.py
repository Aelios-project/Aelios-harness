"""Isolated same-model requests that share an agent's cache, credentials and accounting.

A sidechain is a snapshot, not a fork of the conversation: the live ``agent.items`` list is never appended to.
The request object is installed as ``agent._summary_request`` so the normal provider transport, retry, tracing,
cancellation and token accounting paths are used.  Auxiliary assistant/tool turns exist only inside the request.
"""
from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from typing import Any, Callable

try:
    from . import compaction
except ImportError:
    import compaction  # type: ignore[no-redef]


@dataclass
class Result:
    status: str = "completed"
    text: str = ""
    items: list[dict[str, Any]] = field(default_factory=list)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    tool_results: list[dict[str, Any]] = field(default_factory=list)
    response: dict[str, Any] | None = None
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "completed"

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)


class Request(compaction.SummaryRequest):
    """The live request shape with an isolated, appendable transcript."""

    _LOCAL = {"purpose"}

    def __init__(self, agent: Any, items: list[dict[str, Any]], *, prompt: str, tools: list[dict[str, Any]],
                 purpose: str) -> None:
        super().__init__(agent)
        object.__setattr__(self, "purpose", purpose)
        self.items = copy.deepcopy(items)
        self.prompt = prompt
        self.tools = copy.deepcopy(tools)
        self.request_ends = list(getattr(agent, "request_ends", []))
        cfg = dict(agent.cfg)
        # A request_extra override must not replace the isolated input or the tool set just established.
        raw_extra = cfg.get("request_extra")
        if isinstance(raw_extra, dict):
            extra = dict(raw_extra)
            for key in ("tools", "tool_choice", "parallel_tool_calls", "messages", "input", "system",
                        "instructions", "max_tokens", "max_completion_tokens", "max_output_tokens",
                        "response_format", "text"):
                extra.pop(key, None)
            cfg["request_extra"] = extra
        self.cfg = cfg

    def __setattr__(self, name: str, value: Any) -> None:
        if name in self._LOCAL:
            object.__setattr__(self, name, value)
        else:
            super().__setattr__(name, value)


def _refused(resp: dict[str, Any]) -> bool:
    if resp.get("refusal") or resp.get("stop_reason") == "refusal":
        return True
    return any(part.get("type") == "refusal"
               for item in resp.get("output") or [] if isinstance(item, dict)
               for part in item.get("content") or [] if isinstance(part, dict))


def run(agent: Any, instruction: str, *, tools: list[dict[str, Any]] | None = None,
        allowed_tools: tuple[str, ...] | list[str] | set[str] = (),
        executor: Callable[[str, dict[str, Any]], str] | None = None,
        max_tool_rounds: int = 8, max_tool_calls: int = 16,
        purpose: str = "sidechain", tool_executor: Callable[[str, dict[str, Any]], str] | None = None,
        allowlist: tuple[str, ...] | list[str] | set[str] | None = None) -> Result:
    """Run one isolated request, optionally with an explicit allowlist of tools.

    ``tools`` is the model-visible tool schema.  It is independent from ``allowed_tools`` on purpose: handoff passes
    the exact main-turn schemas but allows no execution, while a memory sidechain can pass only memory schemas and
    allow exactly those names.  No main-turn tool is ever inferred from the registry.
    """
    if getattr(agent, "_sidechain_active", False) or getattr(agent, "_summary_request", None) is not None:
        raise RuntimeError("a sidechain is already running for this session")
    if allowlist is not None:
        allowed_tools = allowlist
    if executor is None:
        executor = tool_executor
    allowed = set(allowed_tools)
    if allowed and executor is None:
        raise ValueError("allowed sidechain tools need an executor")
    forbidden = allowed & {"bash", "read_image", "job"}
    if forbidden:
        raise ValueError("main-turn tools cannot run in a sidechain: " + ", ".join(sorted(forbidden)))
    tools = list(agent.tools if tools is None else tools)
    auxiliary = agent.provider.user([{"type": "input_text", "text": instruction}])
    request = Request(agent, [*agent.items, auxiliary], prompt=agent.prompt, tools=tools, purpose=purpose)
    result = Result(items=copy.deepcopy(request.items))
    last_context = agent.meta.get("last_context_tokens", 0)
    context_est = getattr(agent, "context_est", None)
    previous_purpose = getattr(agent, "_sidechain_purpose", None)
    agent._summary_request = request
    agent._sidechain_active = True
    agent._sidechain_purpose = purpose
    rounds = 0
    executed = 0
    try:
        while True:
            agent._check_cancel()
            resp = agent.call_model()
            agent.account(resp)
            new_items, calls, reply = agent.provider.digest(
                resp, bool(agent.cfg.get("keep_reasoning_items", True)))
            request.items.extend(new_items)
            result.response = resp
            if resp.get("status") != "completed" or _refused(resp):
                result.status = "incomplete" if resp.get("status") != "completed" else "refused"
                result.error = "the sidechain response was empty, incomplete, or refused"
                result.text = reply
                return result
            if not calls:
                if not reply.strip():
                    result.status = "empty"
                    result.error = "the sidechain returned no text"
                    return result
                result.text = reply.strip()
                result.status = "completed"
                return result

            result.tool_calls.extend(calls)
            if not allowed:
                result.status = "tool_calls"
                result.error = "the sidechain model called a tool"
                result.text = reply
                return result
            unknown = [call.get("name") for call in calls if call.get("name") not in allowed]
            if unknown:
                result.status = "tool_not_allowed"
                result.error = "the sidechain model called a tool outside its allowlist: " + ", ".join(
                    str(name) for name in unknown)
                result.text = reply
                return result
            rounds += 1
            if rounds > max_tool_rounds or executed + len(calls) > max_tool_calls:
                result.status = "tool_limit"
                result.error = "the sidechain exceeded its tool budget"
                result.text = reply
                return result

            for call in calls:
                name = str(call.get("name") or "")
                try:
                    args = json.loads(call.get("arguments") or "{}")
                    if not isinstance(args, dict):
                        raise ValueError("arguments must be a JSON object")
                except (ValueError, TypeError) as exc:
                    output = f"{name}: invalid arguments ({exc})"
                else:
                    try:
                        output = executor(name, args)  # type: ignore[misc]
                    except Exception as exc:  # noqa: BLE001 - a tool failure is model-visible, not a transport failure
                        output = f"{name}: the sidechain tool failed ({exc.__class__.__name__}: {exc})"
                    if not isinstance(output, str):
                        output = str(output)
                executed += 1
                result.tool_results.append({"name": name, "output": output})
                request.items.append(agent.provider.tool_result(call.get("call_id"), output))
    finally:
        agent._summary_request = None
        agent._sidechain_active = False
        agent._sidechain_purpose = previous_purpose
        agent.meta["last_context_tokens"] = last_context
        agent.context_est = context_est
        result.items = copy.deepcopy(request.items)