"""The result of the comparison of the start fields with their source: ask for it, keep it, read it back (ADR-134).

The comparison itself runs in a process of its own (``vnx state check``), so one that hangs or breaks never stops the
caller. Only field names, counts, times and codes come through here. ``moved`` and ``not_measured`` are never true.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import signal
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

RESULTS = ("true", "untrue", "moved", "not_measured")
#: seconds a build may compare: it took 7 on the store of this repository at a load of 4, and a busy evening is slower
BUILD_LIMIT_S = 30
#: not_measured codes the doctor does not warn about: the source is not there, or an older release wrote the record.
#: Both are normal for a project, and a check that always warns is read by nobody. worktrees_not_visible is quiet too:
#: the comparison itself cannot answer, whatever the state of the project. Any other code, also a new one, warns.
QUIET_CODES = frozenset({"source_absent", "source_table_absent", "record_without_field",
                         "worktrees_not_visible"})
CHECK = Path(__file__).resolve().parents[1] / "state_cli.py"
NAMES_MAX, DOCTOR_NAMES_MAX, DOCTOR_LIMIT_S = 10, 5, 60  # a person waits for the doctor, so it has its own limit
#: why there is no result at all; any other code in a file is not repeated
CODES = ("not_compared_yet", "limit_is_zero", "limit_unreadable", "project_unknown", "time_limit", "comparison_failed",
         "result_absent", "result_corrupt", "other_index")


def _moment(value: Any) -> Optional[datetime]:
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _line(counts: Dict[str, int], checked: datetime) -> str:
    return (f"state truth: {sum(counts[one] for one in RESULTS)} fields, {counts['untrue']} untrue, {counts['moved']} moved, "
            f"{counts['not_measured']} not measured (checked {checked.astimezone(timezone.utc):%H:%M:%S}Z)")


def not_measured(code: str) -> Dict[str, Any]:
    return {"status": "not_measured", "code": code, "checked_at": _now(), "line": f"state truth: not measured ({code})"}


def summary(fields: List[Dict[str, Any]], index_built_at: Optional[str]) -> Dict[str, Any]:
    """The short form of the rows of one comparison; at most ten names per result, the counts are of all.

    A code the doctor warns about is named before a quiet one, so the ten never hide it."""
    counts, checked = dict.fromkeys(RESULTS, 0), _now()
    names: Dict[str, Dict[str, str]] = {one: {} for one in RESULTS[1:]}
    for row in sorted(fields, key=lambda one: one["code"] in QUIET_CODES):
        counts[row["result"]] += 1
        if row["result"] != "true" and len(names[row["result"]]) < NAMES_MAX:
            names[row["result"]][row["field"]] = row["code"]
    return {"status": "measured", "checked_at": checked, "index_built_at": index_built_at, "counts": counts,
            "names": names, "line": _line(counts, _moment(checked))}


def measure(state_dir: Path, project_id: str, limit: Optional[int], checkout: Optional[Path] = None) -> Dict[str, Any]:
    """The summary of a comparison that may take ``limit`` seconds; without an answer ``not_measured`` with its code.

    ``checkout``: the folder to run in, default the current one; the expected beacons come from the checkout there."""
    if not limit:
        return not_measured("limit_unreadable" if limit is None else "limit_is_zero")
    if not project_id:
        return not_measured("project_unknown")
    command = [sys.executable, str(CHECK), "check", "--json", "--state-dir", str(state_dir.absolute()), "--project-id", project_id]
    try:  # the alarm ends the check when the caller dies before its own limit
        done = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=limit, cwd=checkout,
                              preexec_fn=lambda: signal.alarm(limit + 5))
        found = json.loads(done.stdout)
        return summary(found["fields"], found["index_built_at"])
    except subprocess.TimeoutExpired:
        return not_measured("time_limit")
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):  # vnx-silent-except: the code says it
        return not_measured("comparison_failed")


def kept(index: Any) -> Dict[str, Any]:
    """The result that ``t0_index.json`` carries. One of another index says nothing, so it is ``not_measured``."""
    block = index.get("state_truth") if isinstance(index, dict) else None
    if not isinstance(block, dict):
        return not_measured("result_absent")
    if block.get("status") != "measured":
        return not_measured(block["code"] if block.get("code") in CODES else "result_corrupt")
    built, checked, counts = _moment(block.get("index_built_at")), _moment(block.get("checked_at")), block.get("counts")
    if built is None or built != _moment(index.get("timestamp")):
        return not_measured("other_index")
    if not checked or not isinstance(counts, dict) or not all(type(counts.get(one)) is int for one in RESULTS):
        return not_measured("result_corrupt")
    return {**block, "line": _line(counts, checked)}


@contextlib.contextmanager
def index_lock(state_dir: Path) -> Iterator[None]:
    """Held by every write of ``t0_index.json``, so a late result never lands on the index of a newer build."""
    state_dir.mkdir(parents=True, exist_ok=True)
    with (state_dir / ".t0_index.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def doctor_row(state_dir: Path, project_root: Path) -> Optional[Tuple[str, str]]:
    """``(pass|warn|fail, text)`` for both doctors; None when this project never built a state."""
    if not any((state_dir / name).exists() for name in ("t0_index.json", "t0_state.json")):
        return None
    from project_root import resolve_project_id
    from vnx_paths import project_id_from_state_dir
    try:
        project_id = project_id_from_state_dir(state_dir) or resolve_project_id(project_root)
    except RuntimeError:  # vnx-silent-except: measure() answers project_unknown, which warns
        project_id = ""
    found = measure(state_dir, project_id, DOCTOR_LIMIT_S, project_root)
    if found["status"] != "measured":
        return "warn", found["line"]
    unmeasured = found["names"]["not_measured"]
    loud = any(code not in QUIET_CODES for code in unmeasured.values())
    status = "fail" if found["counts"]["untrue"] else "warn" if loud else "pass"
    if status == "pass":
        return status, found["line"]
    bad = {**found["names"]["untrue"], **unmeasured}
    shown = ", ".join(f"{name} ({code})" for name, code in list(bad.items())[:DOCTOR_NAMES_MAX])
    return status, f"{found['line']}: {shown}; see: vnx state check"
