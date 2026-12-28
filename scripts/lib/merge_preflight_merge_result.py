"""The ``merge_result`` preflight of the merge door (ADR-109 decisions 3, 4 and 8).

GO only when the store says exactly ``pass`` for this project (ADR-007), PR, head and the tip that the base has
on origin now, and git gives the same tree again. All else is a NO-GO that asks for the test, never for a review.
"""
from __future__ import annotations

import os
import re
import socket
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Tuple

import config_registry
import config_store_db
from merge_result_store import _OPEN, _OUTCOMES, MergeResultStore, _filled, _is_sha

MODE_KEY, UNREADABLE = "VNX_MERGE_RESULT_MODE", "evidence_unreadable"


def read_mode(active_store: Callable[[], tuple]) -> Tuple[str, str]:
    """``(mode, note)``: all but exactly ``off`` is ``enforce``; the note names an unknown or unreadable value."""
    try:
        state_dir, project_id = active_store()
        resolver = config_store_db.make_db_resolver(lambda _pid: state_dir, raise_on_error=True) if project_id else None
        value, source = config_registry.resolve_with_source(
            MODE_KEY, project_id, resolver, use_default_resolver=False, strict_resolver=True)
    except Exception as exc:  # vnx-silent-except: it closes the door, and the note names the type
        value, source = None, type(exc).__name__
    if value in ("off", "enforce"):
        return value, ""
    what = f"cannot be read ({source})" if value is None else f"has the unknown value {value[:40]!r}"
    return "enforce", f"{MODE_KEY} {what}: read as enforce"


def _without_row(store: MergeResultStore, pr: int, head: str, branch: str, seen: Dict[str, Any]) -> Tuple[str, str]:
    """Why the pair has no evidence: a damaged row, a base that moved after a pass, or no test."""
    tip = seen["base_sha"]
    rows = [row for row in store.runs(pr, limit=-1) if row["head_sha"] == head]  # -1: every row
    if any(row["base_sha"] == tip for row in rows):
        return UNREADABLE, "the run of this pair is damaged"
    seen["state"] = "missing"
    tested = next((row["base_sha"] for row in rows if row["state"] == "pass"), None)
    if tested is None:
        return "not_tested", f"no test of head {head[:12]} merged with {branch} at {tip[:12]}"
    return "main_moved", f"tested with {branch} at {tested[:12]}, now at {tip[:12]}; the review stays valid"


def _look(root, state_dir, project_id, pr, head, branch, read_tip, read_tree, seen: Dict[str, Any]) -> Tuple[str, str]:
    """``(reason_code, text)``; an empty code is the only GO. ``seen`` gets what was read."""
    if not (_filled(project_id) and type(pr) is int and pr > 0 and _is_sha(head)):
        return UNREADABLE, "the project, the PR number or the head is not known"
    try:
        tip = read_tip(root, branch) if _filled(branch) else None
    except Exception as exc:  # vnx-silent-except: a NO-GO that names the type
        tip = type(exc).__name__
    if not _is_sha(tip):
        return "base_unreadable", f"the tip of {branch!r} on origin cannot be read ({str(tip)[:40]})"
    seen["base_sha"] = tip
    store = MergeResultStore(state_dir, project_id, lambda: datetime.now(timezone.utc), timedelta(0),
                             os.getpid(), socket.gethostname())  # reads only: the clock and the pid are not used
    found = store.evidence(pr, head, tip)
    for name in ("run_id", "result_tree", "state"):
        seen[name] = value if isinstance(value := getattr(found, name), str) else None
    if found.state == "unreadable":
        return _without_row(store, pr, head, branch, seen)
    if found.state in _OPEN:
        return "run_open", f"the test is {found.state}"
    if found.state in _OUTCOMES and found.state != "pass":
        return found.state, f"the test with {branch} at {tip[:12]} did not pass: {found.reason}"
    if found.state != "pass" or not re.fullmatch(r"[0-9a-f]{32}", found.run_id) or not _is_sha(found.result_tree):
        return UNREADABLE, "a field of the run is empty or unknown"
    try:
        tree = read_tree(root, tip, head)
    except Exception as exc:  # vnx-silent-except: a NO-GO that names the type
        tree = type(exc).__name__
    if not _is_sha(tree):
        return "tree_unreadable", f"git merge-tree gives no tree ({str(tree)[:40]})"
    if tree != found.result_tree:
        return "tree_mismatch", "git merge-tree gives another tree than the tested one"
    return "", f"pass on head {head[:12]} merged with {branch} at {tip[:12]}"


def check_merge_result(project_root: Path, state_dir: Path, project_id: str, pr_number: int, head_sha: str, base_branch: str,
                       mode: str, read_tip: Callable[[Path, str], str], read_tree: Callable[[Path, str, str], str]) -> Dict[str, Any]:
    seen: Dict[str, Any] = {"run_id": None, "head_sha": head_sha, "base_sha": None, "result_tree": None, "mode": mode, "state": None}
    try:
        code, text = _look(project_root, state_dir, project_id, pr_number, head_sha, base_branch, read_tip, read_tree, seen)
    except Exception as exc:  # vnx-silent-except: a NO-GO that names the type
        code, text = UNREADABLE, f"the evidence cannot be read ({type(exc).__name__})"
    message = f"{code}: {text}; run `vnx merge-result run {pr_number}`" if code else text
    return {"verdict": "NO-GO" if code else "GO", "message": " ".join(message.split()), "reason_code": code, "mode": mode,
            "overridden": False, "override_reason": None, "evidence": seen}
