"""The ``test_stability`` preflight of the merge door (ADR-129): GO only when every attempt of ``Test stability`` on the exact head is green."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import ci_contexts
from merge_result_store import _is_sha

STABILITY_MODE = ("VNX_TEST_STABILITY_MODE", ("off", "warn", "require"))  # the key, and its words with the strictest last
CHECK = ci_contexts.RequiredCheck("Test stability", 15368)  # the app id of GitHub Actions
RED, RUNNING, MISSING, UNREADABLE = "stability_red", "stability_running", "stability_missing", "stability_unreadable"
WHAT_TO_DO = {
    RED: "read the summary of the job `Test stability`: it names the test to repair; a rerun on this head does not clear it, a new commit does (a fault of GitHub: --override-stability)",
    RUNNING: "wait until the job has finished, then run the door again",
    MISSING: "a head from before #3807 has the check under the old name `Test stability (advice)`; closing and opening the pull request starts it again",
    UNREADABLE: "find out why the checks of this head cannot be read, then run the door again"}


def _look(project_root: Path, head_sha: str) -> Tuple[str, str]:
    """``(reason_code, text)``; an empty code is the only GO."""
    if not _is_sha(head_sha):
        return UNREADABLE, "the head is not known"
    (seen,) = ci_contexts.evaluate_commit(project_root, head_sha, required_contexts=[CHECK], attempts="all")
    if seen.state in ci_contexts.TRANSIENT_STATES or seen.run_alive:
        return RUNNING, seen.detail
    foreign = seen.state == ci_contexts.STATE_UNVERIFIED and seen.job_key  # the job is known: the name is there, from another app
    if foreign or seen.state in (ci_contexts.STATE_NEVER_CREATED, ci_contexts.STATE_NO_RUN):
        return MISSING, seen.detail
    if seen.state not in (ci_contexts.STATE_PASSED, ci_contexts.STATE_FAILED) or not seen.conclusions:
        return UNREADABLE, f"{seen.state}: {seen.detail}"
    counted = {word for word in seen.conclusions if word != "cancelled"} or {"cancelled"}
    return "" if counted == {"success"} else RED, "concluded " + " and ".join(sorted(word or "nothing" for word in counted))


def check_stability(project_root: Path, head_sha: str, mode: str, override: Optional[str]) -> Dict[str, Any]:
    """The gate result: only exactly ``warn``, or an ``override`` with a reason, passes with a code."""
    try:
        code, text = _look(project_root, head_sha)
    except Exception as exc:  # vnx-silent-except: a NO-GO that names the type
        said = f": {exc}"[:200] if isinstance(exc, ci_contexts.CIContextsError) else ""
        code, text = UNREADABLE, f"the checks cannot be read ({type(exc).__name__}{said})"
    go, reason = not code or mode == "warn", (override or "").strip()
    note = "" if override is None else ("; --override-stability was not needed" if go else f"; overridden: {reason}" if reason  # before the advice: the override report cuts a long line
                                        else "; override refused: --override-stability needs a non-empty reason")
    message = f"{'WARN ' if go else ''}{code}: {text}{note}; {WHAT_TO_DO[code]}" if code else text + note
    opened = bool(reason) and not go
    return {"verdict": "GO" if go or opened else "NO-GO", "message": message, "reason_code": code, "mode": mode, "overridden": opened,
            "override_reason": reason if opened else None, "override_unnecessary": go and override is not None}
