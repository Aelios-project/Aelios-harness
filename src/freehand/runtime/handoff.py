"""Same-model, same-cache handoff letters for coding sessions.

The main transcript is never sent through a separate summarizer prompt.  A handoff request is the exact live
request prefix plus one appended instruction, so the model that did the work writes to its next self while the
provider can still reuse its hot prompt cache.
"""
from __future__ import annotations

import time
from typing import Any

try:
    from . import compaction
except ImportError:
    import compaction  # type: ignore[no-redef]

DEFAULTS = {
    "enabled": False,
    "threshold_ratio": 0.78,
    "threshold_tokens": None,
    "keep_recent_tokens": 16384,
    "model_overrides": {},
}
PREFIX = ("The earlier conversation was handed off to you by your previous self. "
          "Continue from this letter and the recent original turns that follow it.\n\n<handoff-letter>\n")
SUFFIX = "\n</handoff-letter>"
SECTIONS = (
    "当前目标与硬性约束",
    "已确认的事实与踩坑",
    "已完成改动（精确文件路径、关键符号、验证结果）",
    "此刻现场状态（刚才做到哪一步、当前阻塞点）",
    "未完成与下一步",
)
INSTRUCTION = """Write a handoff letter from yourself to the next version of yourself that will wake up in this same coding session.
You are the same model that has been doing the work. Write in the first person, to "the next me".
The current absolute time is {now}. Use absolute dates and times, not relative phrases such as "just now" or "yesterday".

Read the complete conversation above, including any earlier handoff letter. Fold still-relevant older facts and the earlier letter into this one new letter; do not merely append a second summary. Preserve exact file paths, symbols, commands, errors, user requirements and verification results. Never invent a file operation, test result, or decision. Carry every unfinished item forward, and drop work that is genuinely settled.

Return only the letter body, with exactly these five section headings in this order and no preamble:
## 当前目标与硬性约束
## 已确认的事实与踩坑
## 已完成改动（精确文件路径、关键符号、验证结果）
## 此刻现场状态（刚才做到哪一步、当前阻塞点）
## 未完成与下一步

Do not call a tool. Do not continue the coding task. Do not describe these instructions."""


def validate(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("handoff must be a JSON object")
    if set(value) - (set(DEFAULTS) | {"model_overrides"}):
        raise ValueError("unknown handoff setting")
    if "enabled" in value and type(value["enabled"]) is not bool:
        raise ValueError("handoff.enabled must be true or false")
    if "threshold_ratio" in value:
        ratio = value["threshold_ratio"]
        if isinstance(ratio, bool) or not isinstance(ratio, (int, float)) or not 0 < ratio <= 1:
            raise ValueError("handoff.threshold_ratio must be a number greater than 0 and at most 1")
    budgets(value)
    overrides = value.get("model_overrides", {})
    if not isinstance(overrides, dict):
        raise ValueError("handoff.model_overrides must be an object")
    for key, entry in overrides.items():
        if not isinstance(key, str) or "/" not in key or not isinstance(entry, dict):
            raise ValueError("handoff.model_overrides uses provider/model keys and object values")
        if set(entry) - {"threshold_ratio", "threshold_tokens", "keep_recent_tokens"}:
            raise ValueError("model handoff overrides only accept threshold and retention settings")
        if "threshold_ratio" in entry:
            ratio = entry["threshold_ratio"]
            if isinstance(ratio, bool) or not isinstance(ratio, (int, float)) or not 0 < ratio <= 1:
                raise ValueError("handoff.threshold_ratio must be a number greater than 0 and at most 1")
        budgets(entry)
    return value


def budgets(obj: dict[str, Any]) -> None:
    for key in ("threshold_tokens", "keep_recent_tokens"):
        if key not in obj or (key == "threshold_tokens" and obj[key] is None):
            continue
        n = obj[key]
        if type(n) is not int or not (1 if key == "threshold_tokens" else 0) <= n <= 2**53 - 1:
            label = "positive" if key == "threshold_tokens" else "non-negative"
            raise ValueError(f"handoff.{key} must be a {label} safe integer")


def settings(cfg: dict[str, Any]) -> dict[str, Any]:
    value = validate(cfg.get("handoff"))
    result = {**{k: v for k, v in DEFAULTS.items() if k != "model_overrides"},
              **{k: v for k, v in value.items() if k != "model_overrides"}}
    key = f"{cfg.get('provider', 'openai-responses')}/{cfg.get('model', '')}"
    result.update(value.get("model_overrides", {}).get(key, {}))
    return result


def threshold(cfg: dict[str, Any], resolved: dict[str, Any]) -> int | None:
    """The first context size at which a handoff is due, or None when it cannot be known."""
    fixed = resolved["threshold_tokens"]
    window = cfg.get("context_window")
    ratio_limit = None
    if isinstance(window, int) and not isinstance(window, bool) and window > 0:
        ratio_limit = max(1, int(window * float(resolved["threshold_ratio"])))
    if fixed is not None:
        return min(fixed, ratio_limit) if ratio_limit is not None else fixed
    return ratio_limit


def _user_start(item: dict[str, Any]) -> bool:
    text = compaction.text(item.get("content"))
    return (compaction.user_start(item) and not text.startswith(PREFIX)
            and not text.startswith("[handoff-letter]") and not text.startswith("<aelios-memory>"))


def _answered(segment: list[dict[str, Any]]) -> bool:
    """Whether a user question has an assistant answer after it (not merely reasoning or a harness note)."""
    return any(item.get("role") == "assistant" for item in segment[1:])


def prepare(items: list[dict[str, Any]], keep_tokens: int) -> dict[str, Any] | None:
    """Split *items* at complete user-question-through-assistant-answer boundaries.

    The newest complete exchange is always kept, even when it alone exceeds the budget.  A trailing question that
    has not been answered yet is kept too, so an automatic handoff at the start of a turn never consumes the new
    request.  ``None`` means there is no safe, useful handoff to make.
    """
    if not items:
        return None
    starts = [i for i, item in enumerate(items) if _user_start(item)]
    if not starts:
        return None

    pending: set[Any] = set()
    for i, item in enumerate(items):
        if i in starts and pending:
            return None
        calls, results = compaction.calls_and_results(item)
        pending.update(call for call in calls if call)
        pending.difference_update(result for result in results if result)
    if pending:
        return None

    complete: list[tuple[int, int]] = []
    tail_start: int | None = None
    for n, start in enumerate(starts):
        end = starts[n + 1] if n + 1 < len(starts) else len(items)
        if n == len(starts) - 1 and not _answered(items[start:end]):
            tail_start = start
        else:
            complete.append((start, end))

    selected = tail_start if tail_start is not None else len(items)
    used = compaction.estimate(items[selected:])
    for n in range(len(complete) - 1, -1, -1):
        start, end = complete[n]
        cost = compaction.estimate(items[start:end])
        if n == len(complete) - 1 or used + cost <= keep_tokens:
            selected = start
            used += cost
        else:
            break
    if selected <= 0:
        # Keep the newest complete exchange no matter what.  If the budget would otherwise retain every item,
        # leave the oldest exchange (or an earlier handoff prefix) in the history so a manual handoff still
        # has something to fold and a second letter can never be a no-op.
        if len(complete) >= 2:
            selected = complete[1][0]
        elif complete and complete[0][0] > 0:
            selected = complete[0][0]
        else:
            return None
    if selected <= 0:
        return None
    history, kept = items[:selected], items[selected:]
    if not history:
        return None
    # A memory/handoff prefix must not be mistaken for foldable conversation: at least one complete real exchange
    # has to be inside the history, or a manual handoff would replace only the note and report success.
    if not any(end <= selected for _start, end in complete):
        return None
    previous = ""
    for item in history:
        text = compaction.text(item.get("content"))
        if text.startswith(PREFIX) and text.endswith(SUFFIX):
            previous = text[len(PREFIX):-len(SUFFIX)]
    return {"cut": selected, "history": history, "kept": kept, "previous": previous,
            "tokens": used, "tail_start": tail_start}


def instruction(now: float | None = None) -> str:
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now)) if now is not None else \
        time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime())
    return INSTRUCTION.format(now=stamp)


def required_sections(letter: str) -> bool:
    positions = [letter.find(section) for section in SECTIONS]
    return all(position >= 0 for position in positions) and positions == sorted(positions)