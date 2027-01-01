"""May an automatic compaction of a T0 go through now? The decision only: no output, no writes.

Operator decision B-20270101-f8e0ae49: a full session compacts itself, on a brief that is fresh.
A PreCompact hook that holds one is asked again at every next request, and a hold while the window is
really full makes the request fail. So ``decide`` holds only below a ceiling, on a brief not proven
fresh; an unreadable input lets the compaction through, as ``reason`` ``unreadable`` with a ``code``.

The brief is fresh when its modification time lies in a write of this transcript that succeeded, no
compaction came after that write, and the context grew at most ``max_growth`` tokens since the request
that issued it. A ``Decision`` holds numbers and the constants below, never text of the brief or the
transcript.
"""
from __future__ import annotations

import json
import os
import stat
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator, Optional, Tuple, Union

_LIB_DIR = Path(__file__).resolve().parent
if str(_LIB_DIR) not in sys.path:
    sys.path.insert(0, str(_LIB_DIR))

import t0_context_budget as budget

TYPED, UNREADABLE, FRESH, CEILING, HOLD = "typed", "unreadable", "fresh", "ceiling", "hold"
NO_TRANSCRIPT, NO_SIZE, UNKNOWN_MODEL, BRIEF_ERROR = "no_transcript", "no_size", "unknown_model", "brief_error"
BRIEF_MISSING, NOT_WRITTEN_HERE = "brief_missing", "not_written_here"
WRITTEN_BEFORE_COMPACTION, GROWN = "written_before_compaction", "grown"

BRIEF_NAME = "daily-log/handoff.md"
_SLACK_NS = 1_000_000_000
# Lines are not strictly in time order, so the scan for the write goes on this much past the brief's time.
_ORDER_MARGIN_NS = 60 * _SLACK_NS
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


@dataclass(frozen=True)
class Decision:
    """``code`` is None for ``typed`` and ``fresh``; a number is None when it was not measured."""

    allow: bool
    reason: str
    code: Optional[str] = None
    tokens: Optional[int] = None
    growth: Optional[int] = None
    ceiling: Optional[int] = None


def _entries(path: Path) -> Iterator[dict]:
    """The entries, newest first, without sidechains and without broken lines."""
    for raw in budget._read_lines_backwards(path):
        try:
            entry = json.loads(raw)
        except (ValueError, RecursionError):
            continue
        if isinstance(entry, dict) and entry.get("isSidechain") is not True:
            yield entry


def _regular_file(path: Path) -> Optional[os.stat_result]:
    """None for what is no regular file (never opened: a pipe would block); OSError when it cannot be read."""
    found = os.stat(path)
    if not stat.S_ISREG(found.st_mode):
        return None
    with open(path, "rb"):
        return found


def _context_window(path: Path) -> Optional[int]:
    """``context_window`` of the model of the last request, None when the registry does not have it."""
    model = next((e["message"].get("model") for e in _entries(path) if budget._usage_total(e) is not None), None)
    if not isinstance(model, str):
        return None
    try:
        from providers import provider_registry
        key = provider_registry.resolve_model_identity("anthropic", model.removesuffix("[1m]"))
        window = provider_registry.load()["anthropic"].models[key].context_window
    except Exception:  # not in the registry, or no readable registry: the caller reports unknown_model
        return None
    return window if window and window > 0 else None


def _brief_mtime_ns(brief: Optional[Path]) -> Optional[int]:
    """Modification time of a brief with content, None when there is none; OSError or ValueError otherwise."""
    try:
        found = _regular_file(brief) if brief is not None else None
    except (FileNotFoundError, NotADirectoryError):
        return None
    return found.st_mtime_ns if found and found.st_size else None


def _time_ns(entry: dict) -> Optional[int]:
    value = entry.get("timestamp")
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return (at - _EPOCH) // timedelta(microseconds=1) * 1000
    except (AttributeError, TypeError, ValueError, OverflowError):  # also a time without a zone
        return None


def _blocks(entry: dict, entry_type: str, block_type: str, id_field: str) -> list:
    message = entry.get("message")
    content = message.get("content") if entry.get("type") == entry_type and isinstance(message, dict) else None
    return [b for b in (content if isinstance(content, list) else ())
            if isinstance(b, dict) and b.get("type") == block_type and isinstance(b.get(id_field), str)]


def _writes_brief(block: dict, brief: Path) -> bool:
    args = block.get("input")
    if not isinstance(args, dict):
        return False
    if block.get("name") == "Bash":
        command = args.get("command")
        return isinstance(command, str) and BRIEF_NAME in command and args.get("run_in_background", False) is False
    target = args.get("file_path")
    if block.get("name") not in ("Write", "Edit") or not isinstance(target, str):
        return False
    try:
        return os.path.isabs(target) and os.path.realpath(target) == os.path.realpath(brief)
    except (OSError, ValueError):
        return False


def _issued_write(entry: dict, results: dict, brief: Path, mtime: int) -> bool:
    """True when this entry issued the write that gave the brief its time; drops its calls from ``results``."""
    called = _time_ns(entry)
    hit = False
    for block in _blocks(entry, "assistant", "tool_use", "id"):
        returned = results.pop(block["id"], None)
        if called is not None and returned is not None and called - _SLACK_NS <= mtime <= returned + _SLACK_NS:
            hit = hit or _writes_brief(block, brief)
    return hit


def _base_size(entry: dict, older: Iterator[dict]) -> Optional[int]:
    """Size of the request that issued the write, else of the last one before it in the same context."""
    while entry is not None and not budget._is_compact_boundary(entry):
        size = budget._usage_total(entry)
        if size is not None:
            return size
        entry = next(older, None)
    return None


def _not_fresh(path: Path, brief: Path, mtime: int, tokens: int, max_growth: int) -> Tuple[Optional[str], Optional[int]]:
    """``(code, growth)``; code None means fresh. Without a size before the write the growth is unproven: grown."""
    results: dict = {}  # id -> time of a good result that is late enough, until its call is seen
    compacted = False
    entries = _entries(path)
    for entry in entries:
        compacted = compacted or budget._is_compact_boundary(entry)
        at = _time_ns(entry)
        if at is not None:
            for block in _blocks(entry, "user", "tool_result", "tool_use_id"):
                if block.get("is_error", False) is False and mtime <= at + _SLACK_NS:
                    results[block["tool_use_id"]] = at
        if _issued_write(entry, results, brief, mtime):
            if compacted:
                return WRITTEN_BEFORE_COMPACTION, None
            base = _base_size(entry, entries)
            growth = None if base is None else tokens - base
            return (None if growth is not None and growth <= max_growth else GROWN), growth
        if at is not None and at < mtime - _ORDER_MARGIN_NS and not results:
            break
    return NOT_WRITTEN_HERE, None


def decide(transcript_path: Union[str, Path, None], brief: Optional[Path], trigger: Optional[str], *,
           hard_tokens: int, max_growth: int = 40_000) -> Decision:
    """Whether the compaction may go through; ``brief`` is resolved by the caller, None when there is none.
    The ceiling is the smaller of ``hard_tokens`` and 90 percent of the model's ``context_window``."""
    if trigger != "auto":
        return Decision(True, TYPED)
    try:
        path = Path(transcript_path or "").expanduser()
        if _regular_file(path) is None:
            return Decision(True, UNREADABLE, NO_TRANSCRIPT)
    except (OSError, TypeError, ValueError, RuntimeError):
        return Decision(True, UNREADABLE, NO_TRANSCRIPT)
    try:
        tokens = budget.measure(path).tokens
    except (ValueError, RecursionError):  # a line that json refuses in another way than as broken
        tokens = None
    if tokens is None:
        return Decision(True, UNREADABLE, NO_SIZE)
    try:
        window = _context_window(path)
        if window is None:
            return Decision(True, UNREADABLE, UNKNOWN_MODEL, tokens)
        ceiling = min(hard_tokens, window * 9 // 10)
        try:
            mtime = _brief_mtime_ns(brief)
        except (OSError, ValueError):
            return Decision(True, UNREADABLE, BRIEF_ERROR, tokens, None, ceiling)
        code, growth = BRIEF_MISSING, None
        if mtime is not None:
            code, growth = _not_fresh(path, brief, mtime, tokens, max_growth)
    except OSError:  # the transcript went away during the scan
        return Decision(True, UNREADABLE, NO_TRANSCRIPT, tokens)
    if code is None:
        return Decision(True, FRESH, None, tokens, growth, ceiling)
    full = tokens >= ceiling
    return Decision(full, CEILING if full else HOLD, code, tokens, growth, ceiling)


def instruction(brief: Path) -> str:
    """The fixed instruction for the summary; only the path varies."""
    return (f"Begin the summary with this order: read {brief} completely before anything else. "
            "Keep the work rules, the decisions with their numbers, the open questions and the next steps, "
            "word for word where they are short.")
