"""The ``test_stability`` preflight of the merge door (ADR-129): GO only when every run of the job ``Test stability`` that
GitHub Actions made on the exact head ended in ``success``; a cancelled run does not count beside another one."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

import ci_contexts
import merge_preflight_merge_result
from merge_result_store import _is_sha

MODE_KEY, MODES = "VNX_TEST_STABILITY_MODE", ("off", "warn", "require")
CHECK = ci_contexts.RequiredCheck("Test stability", 15368)  # the app id of GitHub Actions
RED, RUNNING, MISSING, UNREADABLE = "stability_red", "stability_running", "stability_missing", "stability_unreadable"
WHAT_TO_DO = {
    RED: "read the summary of the job `Test stability`: it names the test to repair",
    RUNNING: "wait until the job has finished, then run the door again",
    MISSING: "a head from before #3807 has the check under the old name `Test stability (advice)`; "
             "closing and opening the pull request starts it again",
    UNREADABLE: "find out why the checks of this head cannot be read, then run the door again"}


def read_mode(active_store: Callable[[], tuple]) -> Tuple[str, str]:
    return merge_preflight_merge_result.read_mode(active_store, MODE_KEY, MODES)


def _look(project_root: Path, head_sha: str) -> Tuple[str, str]:
    """``(reason_code, text)``; an empty code is the only GO."""
    if not _is_sha(head_sha):
        return UNREADABLE, "the head is not known"
    (seen,) = ci_contexts.evaluate_commit(project_root, head_sha, required_contexts=[CHECK])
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
    message = f"{code}: {text}; {WHAT_TO_DO[code]}" if code else text
    go, reason = not code or mode == "warn", (override or "").strip()
    message = f"WARN {message}" if code and go else message
    if override is not None:
        message += ("; --override-stability was not needed" if go else f"; overridden: {reason}" if reason
                    else "; override refused: --override-stability needs a non-empty reason")
    opened = bool(reason) and not go
    return {"verdict": "GO" if go or opened else "NO-GO", "message": message, "reason_code": code, "mode": mode, "overridden": opened,
            "override_reason": reason if opened else None, "override_unnecessary": go and override is not None}
