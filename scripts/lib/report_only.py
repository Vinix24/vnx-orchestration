"""Whether a dispatch may only write its own report, answered from its spec (OI-3147, OI-3259).

Only ``dispatch_paths`` and the dispatch id count: never the role, the task class, the report
text or anything else the worker can influence. A leaf module: ``envelope_govern`` and
``gate_findings_bridge`` both import it.
"""

from __future__ import annotations

import posixpath
import re
from pathlib import Path
from typing import Optional

from report_body_contract import validate_body

_ACCESS = ("read", "write", "read_write", "create")


def _entry(raw: object) -> Optional[tuple[str, str]]:
    """``(path, access)`` of a spec dict or a ``path:access`` string; None when malformed."""
    if isinstance(raw, str):
        path, sep, access = raw.rpartition(":")
        if not sep or access not in _ACCESS:
            path, access = raw, "read_write"
    elif isinstance(raw, dict):
        path, access = raw.get("path"), raw.get("access", "read_write")
    else:
        return None
    if not isinstance(path, str) or not path or access not in _ACCESS:
        return None
    return path, access


def is_report_only(dispatch_id: object, dispatch_paths: object) -> bool:
    """True only when the one non-``read`` entry is ``read_write`` on this dispatch's own report."""
    if not isinstance(dispatch_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", dispatch_id):
        return False
    if not isinstance(dispatch_paths, (list, tuple)):
        return False
    entries = [_entry(raw) for raw in dispatch_paths]
    if None in entries:
        return False
    writable = [e for e in entries if e[1] != "read"]
    if len(writable) != 1 or writable[0][1] != "read_write":
        return False
    path = writable[0][0]
    if path.endswith("/") or ".." in path.split("/"):
        return False
    return posixpath.normpath(path) == f".vnx/report/{dispatch_id}.md"


def report_problem(report: Path) -> Optional[str]:
    """Why ``report`` is no deliverable, naming it; None when it passes the body contract."""
    try:
        result = validate_body(report.read_text(encoding="utf-8"))
    except (OSError, UnicodeError) as exc:
        return f"report {report.name} is missing or unreadable ({type(exc).__name__})"
    if result.valid:
        return None
    return f"report {report.name} fails the report contract (missing={result.missing}, placeholder={result.placeholder})"


def phantom_signal(dispatch_id: str, dispatch_paths: object, data_dir: Path,
                   attempt_started_at=None) -> tuple[bool, Optional[str]]:
    """``(read_only, missing_report)`` for the phantom guard.

    Call before the lane emits its wrapper report: a wrapper is not the worker's deliverable.
    With *attempt_started_at*, a report from before the attempt is a missing report.
    """
    if not is_report_only(dispatch_id, dispatch_paths):
        return False, None
    report = Path(data_dir) / "unified_reports" / f"{dispatch_id}.md"
    if attempt_started_at is not None:
        from governance_emit import report_predates_attempt  # noqa: PLC0415
        if report_predates_attempt(report, attempt_started_at):
            return True, f"report {report.name} is from before this attempt started"
    return True, report_problem(report)
