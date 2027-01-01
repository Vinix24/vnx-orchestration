"""Was the brief read again after the last compaction of this session?

``scripts/hooks/t0_context_guard.py`` holds new work until it was. Neither function raises on what it
reads: the guard must still give its other answers.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Union

from t0_context_budget import _is_compact_boundary, read_lines_backwards


def brief_path(root: Union[str, Path]) -> "Path | None":
    """The resolved brief of the project at ``root``, or None when there is nothing to ask for:
    missing, no regular file, empty, outside the resolved root, or not to be examined."""
    try:
        base = Path(root).resolve()
        brief = (base / "daily-log" / "handoff.md").resolve()
        usable = brief.is_relative_to(base) and brief.is_file() and brief.stat().st_size > 0
    except (OSError, RuntimeError, ValueError):  # RuntimeError: a symlink loop before Python 3.13
        return None
    return brief if usable else None


def _reads_all_of(block: dict, brief: Path) -> bool:
    """A ``Read`` call of the whole brief. A relative path names no file for certain, so it is no read."""
    args = block.get("input")
    if block.get("name") != "Read" or not isinstance(args, dict) or "offset" in args or "limit" in args:
        return False
    target = args.get("file_path")
    try:
        return isinstance(target, str) and Path(target).is_absolute() and Path(target).resolve() == brief
    except (OSError, RuntimeError, ValueError):
        return False


def _blocks(entry: dict, kind: str) -> list:
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return [b for b in content if isinstance(b, dict) and b.get("type") == kind] if isinstance(content, list) else []


def _only_a_first_page(entry: dict) -> bool:
    """Claude Code says on the line of the result that the ``Read`` returned fewer lines than the file has.
    Without two whole numbers nothing is known about a page, and the read counts."""
    result = entry.get("toolUseResult")
    file = result.get("file") if isinstance(result, dict) else None
    got, total = (file.get("numLines"), file.get("totalLines")) if isinstance(file, dict) else (None, None)
    return type(got) is int and type(total) is int and got < total


def unread_since_compaction(transcript_path: Union[str, Path], brief: Path) -> bool:
    """True when the newest compaction, whatever its trigger, has no complete read of ``brief`` after it.
    No compaction, or a transcript that cannot be read: False, the guard never blocks on missing data."""
    succeeded = set()  # read backwards, a result comes before its call
    try:
        for raw in read_lines_backwards(Path(transcript_path).expanduser()):
            if not any(mark in raw for mark in (b"compact_boundary", b'"tool_result"', b'"Read"')):
                continue
            try:
                entry = json.loads(raw)
            except (ValueError, RecursionError):
                continue
            if _is_compact_boundary(entry):
                return True
            if not isinstance(entry, dict) or entry.get("isSidechain") not in (None, False):
                continue
            if entry.get("type") == "user":
                if _only_a_first_page(entry):
                    continue
                succeeded.update(b["tool_use_id"] for b in _blocks(entry, "tool_result")
                                 if isinstance(b.get("tool_use_id"), str) and b.get("is_error") in (None, False))
            elif entry.get("type") == "assistant" and any(
                    isinstance(b.get("id"), str) and b["id"] in succeeded and _reads_all_of(b, brief)
                    for b in _blocks(entry, "tool_use")):
                return False
    except (OSError, RuntimeError, ValueError):
        pass
    return False
