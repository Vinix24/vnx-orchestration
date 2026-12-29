"""The ``merge_result`` preflight of the merge door (ADR-109 decisions 3, 4 and 8).

GO only when the store says exactly ``pass`` for this project (ADR-007), PR, head and the tip that the base has
on origin now, and git gives the same tree again. All else is a NO-GO that asks for the test, never for a review.
After the merge ``read_landed`` and ``read_own_test`` add to that evidence; they refuse nothing and never raise.
"""
from __future__ import annotations

import hashlib
import os
import posixpath
import re
import runpy
import shlex
import socket
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import config_registry
import config_store_db
from merge_result_store import _OPEN, _OUTCOMES, MergeResultStore, _filled, _is_sha

MODE_KEY, UNREADABLE = "VNX_MERGE_RESULT_MODE", "evidence_unreadable"


def _setting(key: str, state_dir: Path, project_id: str) -> Tuple[Optional[str], str]:
    resolver = config_store_db.make_db_resolver(lambda _pid: state_dir, raise_on_error=True) if project_id else None
    return config_registry.resolve_with_source(key, project_id, resolver, use_default_resolver=False, strict_resolver=True)


def read_mode(active_store: Callable[[], tuple], key: str = MODE_KEY, words: Tuple[str, ...] = ("off", "enforce")) -> Tuple[str, str]:
    """``(mode, note)``: what is none of ``words`` is the last, strictest one; the note names an unknown or unreadable value."""
    try:
        state_dir, project_id = active_store()
        value, source = _setting(key, state_dir, project_id)
    except Exception as exc:  # vnx-silent-except: it closes the door, and the note names the type
        value, source = None, type(exc).__name__
    if value in words:
        return value, ""
    what = f"cannot be read ({source})" if value is None else f"has the unknown value {value[:40]!r}"
    return words[-1], f"{key} {what}: read as {words[-1]}"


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


class Unread(Exception):
    """A read after the merge without an answer; its text is safe for the receipt."""


def _why(exc: Exception) -> str:
    return str(exc) if isinstance(exc, Unread) else type(exc).__name__  # another text can hold the command


def read_landed(seen: Dict[str, Any], merged: Dict[str, Any], method: str, git: Callable[..., str]) -> Dict[str, Any]:
    """The merge commit in ``merged`` (the merge-tree record) against the tested pair; what is not read is ``unknown``."""
    sha, landed_tree, base, tree = merged.get("merge_sha"), merged.get("merged_tree"), seen.get("base_sha"), seen.get("result_tree")
    if not all(map(_is_sha, (sha, landed_tree, base, tree))):
        return {"landed": "unknown", "landed_reason": "the merge commit, its tree or the tested pair was not read"}
    same, parent, why = landed_tree == tree, "not_comparable", ""  # a rebase: the parent can be a commit of the PR
    if method != "rebase":
        try:
            first = git("rev-parse", "--verify", f"{sha}^1").strip()
            parent = ("tested" if first == base else "other") if _is_sha(first) else "unknown"
        except Exception as exc:  # vnx-silent-except: the merge is done; the reason is on the receipt
            parent, why = "unknown", _why(exc)
    if parent == "unknown" and same:
        return {"landed": "unknown", "landed_reason": f"the first parent was not read: {why or 'no commit id'}"}
    landed = "untested_base" if parent == "other" else "as_tested" if same else "other_tree"
    return {"landed": landed, "parent": parent, "tree": "tested" if same else "other"}


def _command_that_ran(seen: Dict[str, Any], pr: int, active_store: Callable[[], tuple], check: Dict[str, Any], git: Callable[..., str]) -> str:
    """The text of the tested command, proven by the digest of the run; read where the runner read it."""
    state_dir, project_id = active_store()
    text, _source = _setting("VNX_MERGE_RESULT_COMMAND", state_dir, project_id)
    if text is None:
        raise Unread("the setting of the command cannot be read")
    if not text.strip():
        with tempfile.TemporaryDirectory(prefix="vnx-own-test-") as tmp:
            if git("ls-tree", "-z", "--full-tree", seen["result_tree"], "--", check["CONFIG_FILE"]):
                copy = Path(tmp) / check["CONFIG_FILE"]
                copy.parent.mkdir(parents=True)
                copy.write_text(git("cat-file", "blob", f"{seen['result_tree']}:{check['CONFIG_FILE']}"), encoding="utf-8")
            text = check["read_config_command"](Path(tmp)) or "default steps"
    store = MergeResultStore(state_dir, project_id, lambda: datetime.now(timezone.utc), timedelta(0), os.getpid(), socket.gethostname())
    digests = [row["command_digest"] for row in store.runs(pr, limit=-1) if row["run_id"] == seen["run_id"]]
    if digests != [hashlib.sha256(text.encode("utf-8")).hexdigest()]:
        raise Unread("the command of now is not the one that ran")
    return text


def _names_one(text: str, touched: List[str]) -> bool:
    """Whether the command names one of the files as a whole path, also inside quotes or after ``$ROOT/``."""
    named = lambda words: bool({posixpath.normpath(word) for word in words} & set(touched))
    try:
        return named(re.split(r"[\s\"'`;|&<>()=,:]+", re.sub(r"(\$\{?\w+\}?|\))\"?/", " ", text))) or named(shlex.split(text))
    except ValueError:
        raise Unread("the command cannot be split into words") from None


def read_own_test(seen: Dict[str, Any], pr: int, active_store: Callable[[], tuple], git: Callable[..., str]) -> Dict[str, Any]:
    """``test_command_changed``: does the PR touch what decides its test? None with a reason when that is not read."""
    try:
        from merge_result_gate import _CHECK
        if not (_is_sha(seen.get("base_sha")) and _is_sha(seen.get("head_sha"))):
            raise Unread("the tested pair is not known")
        touched = [p for p in git("diff", "--name-only", "--no-renames", "-z", f"{seen['base_sha']}...{seen['head_sha']}").split("\0") if p]
        check = runpy.run_path(str(_CHECK))
        changed = bool({check["CONFIG_FILE"], check["FABRIC_MARKER"]} & set(touched)) or _names_one(
            _command_that_ran(seen, pr, active_store, check, git), touched)
    except Exception as exc:  # vnx-silent-except: the merge is done; the reason is on the receipt
        return {"test_command_changed": None, "test_command_reason": _why(exc)}
    return {"test_command_changed": changed}
