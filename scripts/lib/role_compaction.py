"""A listed folder without a T0 compacts on a fresh brief too; ``scripts/hooks/t0_context_guard.py`` calls ``answer``.

``vnx guard role`` keeps ``$HOME/.vnx/compaction-roles.tsv``: ``name<TAB>folder<TAB>brief`` per line. A mark says that a compaction
of this session was ``held``, and then that a Stop ``asked`` for the brief, once. Its ledger line comes first (ADR-005): without the
line no mark. State trouble is one line on stderr, without a path, and never changes the answer to a compaction; a Stop then asks nothing.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, NamedTuple, Tuple, Union

import compaction_brief
import compaction_gate as gate
import hook_coverage
import t0_context_budget as budget

LOCK_SECONDS = 2.0
_SAYS = "[VNX context-guard] "
Role = NamedTuple("Role", [("name", str), ("folder", str), ("brief", str)])  # the brief resolved; it may not exist yet


def _say(text: str) -> None:
    sys.stderr.write(f"role_compaction: {text}\n")


def _role(fields: List[str]) -> Union[Role, str]:
    """The role of a line, or the code of its first fault."""
    if len(fields) != 3 or not all(map(str.isprintable, fields)) or not re.fullmatch("[a-z0-9][a-z0-9/_-]{0,63}", fields[0]):
        return "malformed"
    name, folder, brief = fields[0], fields[1].removesuffix("/"), fields[2]  # one slash, as the shim does
    target = os.path.realpath(os.path.join(folder, brief))
    faults = {"folder_not_physical": not os.path.isabs(folder) or os.path.realpath(folder) != folder,
              "folder_missing": not os.path.isdir(folder),
              "brief_outside": os.path.isabs(brief) or not target.startswith(folder + os.sep),
              "brief_not_a_file": os.path.exists(target) and not os.path.isfile(target)}
    return next((code for code, wrong in faults.items() if wrong), Role(name, folder, target))


def _rows(text: str) -> List[Tuple[int, List[str], Union[Role, str]]]:
    """Number, fields and role (or fault) per line; only a line without another fault can be ``folder_twice``."""
    rows = [(at, line.split("\t")) for at, line in enumerate(text.split("\n"), 1) if line.strip() and line[0] != "#"]
    found = [(at, fields, _role(fields)) for at, fields in rows]
    listed = Counter(role.folder for _, _, role in found if isinstance(role, Role))
    return [(at, fields, "folder_twice" if isinstance(role, Role) and listed[role.folder] > 1 else role) for at, fields, role in found]


def _roles(path: Path) -> List[Role]:
    """The good lines, the deepest folder first. No list is no roles; an unreadable one raises, and the guard reports that."""
    if not path.is_file():  # a pipe is never opened: it would hold the hook
        return []
    found = [(at, role) for at, _, role in _rows(path.read_text(encoding="utf-8", errors="surrogateescape"))]
    for at, code in found:
        if isinstance(code, str):
            _say(f"line {at} of the list does not count: {code}")
    return sorted((role for _, role in found if isinstance(role, Role)), key=lambda role: -len(role.folder))


def _remember(mark: Path, role: Role, decision: gate.Decision, stop: bool = False) -> bool:
    """Held, or asked at a Stop: a line and the mark, the first time only; True when both are on disk. Let through: a line, and the
    mark goes, also without the line. One lock holds the check, the line and the mark. A torn line of a writer that died stays a line of its own."""
    import action_ledger_write as writer
    from append_receipt_internals.idempotency import _flock_until
    from atomic_io import atomic_write_text

    ledger = mark.with_name("receipts.ndjson")
    line = {"time": datetime.now(timezone.utc).isoformat(timespec="seconds"), "name": role.name,
            "event": "brief_asked" if stop else "compaction_allowed" if decision.allow else "compaction_held",
            **{field: getattr(decision, field) for field in ("reason", "code", "tokens", "growth", "ceiling")}}
    try:
        try:
            mark.parent.mkdir(mode=0o700, exist_ok=True)
            mark.parent.chmod(0o700)
            with open(mark.with_name(".lock"), "a", encoding="utf-8") as lock:
                if not _flock_until(lock.fileno(), time.monotonic() + LOCK_SECONDS):
                    raise TimeoutError
                first = mark.read_text(encoding="utf-8") == "held" if stop else decision.allow or not mark.exists()
                if first:
                    torn = writer._load(ledger)[-1:] not in (b"", b"\n")
                    writer._append(ledger, b"\n" * torn + json.dumps(line, allow_nan=False).encode() + b"\n")
                    if not decision.allow:
                        atomic_write_text(mark, "asked" if stop else "held")
                return first
        finally:
            if decision.allow:
                mark.unlink(missing_ok=True)
    except (OSError, ValueError) as exc:
        _say(f"compaction not recorded: {type(exc).__name__}")
        return False


def answer(event: str, payload: dict, cwd: str, env: Dict[str, str], *, held: Dict[str, str], keep: str,
           not_fresh: str) -> Union[dict, str, None]:
    """The answer to one hook event, None for silence. The caller checked that the session is attended; the texts are its."""
    places = [place for place in (cwd, env.get("CLAUDE_PROJECT_DIR")) if place]
    if event not in ("PreCompact", "UserPromptSubmit", "Stop") or not env.get("HOME") or any(map(hook_coverage._under_worktree, places)):
        return None
    home = Path(env["HOME"]) / ".vnx"
    roles = _roles(home / "compaction-roles.tsv")
    role = next((r for place in places for r in roles if (os.path.realpath(place) + os.sep).startswith(r.folder + os.sep)), None)
    if role is None:
        return None
    mark = home / "role-compaction" / hashlib.sha256(str(payload.get("session_id")).encode("utf-8", "replace")).hexdigest()
    brief, transcript, texts = Path(role.brief), payload.get("transcript_path"), []
    usable, marked = brief.is_file() and brief.stat().st_size > 0, event == "PreCompact" or mark.exists()
    if event == "Stop" and (payload.get("stop_hook_active") or not marked):
        return None
    if marked:
        decision = gate.decide(transcript, brief, payload.get("trigger") if event == "PreCompact" else "auto",
                               hard_tokens=budget.thresholds().hard)
        why = held[decision.code].format(brief) if decision.reason in (gate.HOLD, gate.CEILING) else ""
        lost = not_fresh if decision.reason == gate.CEILING else ""
        if decision.reason == gate.UNREADABLE:
            _say(f"{event} without a check: {decision.code}")
        if event == "PreCompact":
            _remember(mark, role, decision)
            if not decision.allow:
                return {"decision": "block", "reason": f"{_SAYS}The automatic compaction waits: {why}"}
            return (gate.instruction(brief) if usable else keep) + lost
        if why:
            texts.append(f"{_SAYS}A compaction of this session waits: {why} Put in it the rules, the decisions with their numbers, "
                         "the open questions, the running work and the next steps. The session then compacts by itself."
                         + (" At this size it also compacts without, and what is not in the brief may be lost." if lost else ""))
        if event == "Stop":  # past the ceiling the next request compacts anyway
            return {"decision": "block", "reason": texts[0]} if decision.reason == gate.HOLD and _remember(mark, role, decision, True) else None
    if usable and compaction_brief.unread_since_compaction(str(transcript or ""), brief):
        texts.append(f"{_SAYS}This session was compacted, and the summary loses work rules. Before you go on, read the brief "
                     f"completely, with one Read without offset or limit: {brief} . Where the summary and the brief differ, the "
                     "brief counts. When one Read cannot hold the whole brief, shorten the brief first and then read it.")
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": "\n\n".join(texts)}} if texts else None
