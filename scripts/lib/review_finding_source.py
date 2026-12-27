"""Read-only source of the blocking findings of the review seats.

One project's round ledger in, :class:`Finding` records and exclusion counts out
(track ``leerlus-leest-reviewbevindingen``). Nothing is written and no model is
called. Only positive evidence yields a finding; everything set aside is counted
under its own name. A ledger that cannot be read raises
``review_rounds.RoundLedgerError``.

A finding's text comes from the result record of the reviewer that ran (during a
takeover not the seat) when that record belongs to the row (same head, same
report), else from the row's own report. The report
carries no ``file_path``, so a report-read finding whose text a result record
also names (same project, PR and seat) is folded into the latter.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

import gate_recorder
import review_rounds
from dispatch_identity import normalize_role
from failure_classification import VERDICT_ENTRY_PREFIX
from review_report_counts import _findings_section

# The seats this source reads: a fixed choice over ledger history, so it does not
# follow the configured review stack (a changed stack must not hide older rounds).
DEEPSEEK_SEAT = "deepseek_gate"
SEATS = (review_rounds.CODEX_SEAT, DEEPSEEK_SEAT)
COUNT_NAMES = (
    "findings_unreadable", "empty_outcome", "calibration_excluded", "calibration_unknown",
    "not_error", "role_unknown", "ledger_bad_line", "ledger_absent",
)
_DISPATCH_BUCKETS = ("pending", "completed", "abandoned")
_BRANCH_PREFIX = "dispatch/"
_PLAIN_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_RUBRIC_RE = re.compile(r"^\s*(missing_risk_class:\s*T\d+)\b\s*[—–:-]*\s*")
_EXCLUDED_REASKS = ("confirmed_advisory", "unavailable", "not_run")
_BLOCKING_COUNT_RE = re.compile(r"^Blocking count:[ \t]*(\d+)[ \t]*$", re.MULTILINE)
_BLOCKING_LIST_RE = re.compile(r"^### Blocking[ \t]*$(.*?)(?=^### (?:Advisory|Pre-scan notices)[ \t]*$|\Z)", re.MULTILINE | re.DOTALL)
_BULLET_RE = re.compile(r"^- \[BLOCKING\] ", re.MULTILINE)
_SEVERITY_SUFFIX_RE = re.compile(r"\s*\(original severity: ([^()]*)\)\s*\Z")


@dataclass(frozen=True)
class Finding:
    project_id: str
    pr_number: int
    head_sha: str
    seat: str
    reviewer: str
    role: Optional[str]
    rubric_tag: str
    file_path: str
    line: int
    text: str
    recorded_at: str
    finding_id: str
    branch: str = ""


@dataclass(frozen=True)
class ReviewFindings:
    findings: Tuple[Finding, ...]
    counts: Mapping[str, int]


def _normalised(text: str) -> str:
    return " ".join(_RUBRIC_RE.sub("", text).split()).lower()


def finding_id(project_id: str, pr_number: int, seat: str, file_path: str, text: str) -> str:
    key = f"{project_id}|{pr_number}|{seat}|{file_path}|{_normalised(text)}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]


def builder_dispatch_dir(data_dir: Path, dispatch_id: str) -> Optional[Path]:
    """The one directory of ``dispatch_id`` that holds a spec; ``None`` when none or several.

    The id must be a plain name and the resolved directory must stay inside
    ``<data_dir>/dispatches``.
    """
    if not _PLAIN_ID_RE.fullmatch(dispatch_id):
        return None
    root = (Path(data_dir) / "dispatches").resolve()
    found = []
    for bucket in _DISPATCH_BUCKETS:
        folder = (root / bucket / dispatch_id).resolve()
        if folder.is_relative_to(root) and (folder / "dispatch-spec.json").is_file():
            found.append(folder)
    return found[0] if len(found) == 1 else None


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # vnx-silent-except: None is counted by every caller (unreadable or role_unknown)
        return None


def _builder_role(data_dir: Path, branch: str) -> Optional[str]:
    if not branch.startswith(_BRANCH_PREFIX):
        return None
    folder = builder_dispatch_dir(data_dir, branch[len(_BRANCH_PREFIX):])
    spec = _read_json(folder / "dispatch-spec.json") if folder else None
    role = spec.get("role") if isinstance(spec, dict) else None
    return (normalize_role(role) or None) if isinstance(role, str) else None


def _result_record(state_dir: Path, row: review_rounds.RoundLine) -> Any:
    """The record of ``row.reviewer``; ``None`` when unreadable or its name leaves the results directory."""
    if not _PLAIN_ID_RE.fullmatch(row.reviewer):
        return None
    results = (state_dir / "review_gates" / "results").resolve()
    path = gate_recorder.result_file_path(results, row.reviewer, row.pr_number, "").resolve()
    return _read_json(path) if path.is_relative_to(results) else None


def _from_result(state_dir: Path, row: review_rounds.RoundLine) -> Optional[List[Dict[str, Any]]]:
    """The row's findings from the reviewer's result record; ``None`` when it is not this row's or unusable."""
    record = _result_record(state_dir, row)
    if not isinstance(record, dict) or record.get("commit_sha") != row.head_sha:
        return None
    report = record.get("report_path")
    if not row.report_name or not isinstance(report, str) or Path(report).name != row.report_name:
        return None
    entries = record.get("blocking_findings")
    if not isinstance(entries, list) or not entries:
        return None
    usable = all(
        isinstance(e, dict) and isinstance(e.get("message"), str) and e["message"].strip() for e in entries)
    return entries if usable else None


def _from_report(report_path: str) -> Optional[List[Dict[str, Any]]]:
    """The ``### Blocking`` list of the writer's findings section; ``None`` unless it matches its own count."""
    path = Path(report_path)
    if not path.is_absolute():
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):  # vnx-silent-except: the caller counts findings_unreadable
        return None
    # The raw transcript below can quote a findings section: only the writer's part is read.
    section = _findings_section(re.split(r"^## Gate Output[ \t]*$", text, maxsplit=1, flags=re.MULTILINE)[0])
    declared = _BLOCKING_COUNT_RE.search(section or "")
    listed = _BLOCKING_LIST_RE.search(section or "")
    bullets = _BULLET_RE.split(listed.group(1))[1:] if listed else []
    if declared is None or not bullets or int(declared.group(1)) != len(bullets):
        return None
    entries = []
    for bullet in bullets:
        suffix = _SEVERITY_SUFFIX_RE.search(bullet)
        message = (bullet[:suffix.start()] if suffix else bullet).strip()
        entries.append({"severity": suffix.group(1) if suffix else None, "message": message})
    return entries


def _calibration_exclusion(calibration: Any) -> str:
    """The counter that sets a row aside, ``""`` to keep it. An uncalibrated row (no record) is kept."""
    if calibration is None:
        return ""
    result = calibration.get("reask_result") if isinstance(calibration, dict) else None
    if result == "raised_to_blocking":
        return ""
    if isinstance(result, str) and (result in _EXCLUDED_REASKS or result.startswith("refused:")):
        return "calibration_excluded"
    return "calibration_unknown"


def _row_findings(
    state_dir: Path, data_dir: Path, row: review_rounds.RoundLine, counts: Counter,
) -> List[Tuple[Finding, bool]]:
    """``(finding, read from the report)`` for one eligible row; every exclusion goes into ``counts``."""
    excluded = _calibration_exclusion(row.calibration)
    if excluded or row.blocking_count == 0:
        counts[excluded or "empty_outcome"] += 1
        return []
    entries, from_report = _from_result(state_dir, row), False
    if entries is None:
        entries, from_report = _from_report(row.report_path), True
    if entries is None:
        counts["findings_unreadable"] += 1
        return []
    entries = [e for e in entries if not e["message"].startswith(VERDICT_ENTRY_PREFIX)]
    if not entries:
        counts["empty_outcome"] += 1
        return []
    errors = [e for e in entries if e.get("severity") == "error"]
    counts["not_error"] += len(entries) - len(errors)
    role = _builder_role(data_dir, row.branch)
    return [(_finding(row, role, e), from_report) for e in errors]


def _finding(row: review_rounds.RoundLine, role: Optional[str], entry: Dict[str, Any]) -> Finding:
    text, path, line = entry["message"], entry.get("file_path"), entry.get("line")
    path = path if isinstance(path, str) else ""
    tag = _RUBRIC_RE.match(text)
    return Finding(
        project_id=row.project_id, pr_number=row.pr_number, head_sha=row.head_sha, seat=row.seat,
        reviewer=row.reviewer, role=role, rubric_tag=tag.group(1) if tag else "", file_path=path,
        line=line if type(line) is int else 0, text=text, recorded_at=row.recorded_at,
        finding_id=finding_id(row.project_id, row.pr_number, row.seat, path, text),
        branch=row.branch,
    )


def _deduplicated(found: List[Tuple[Finding, bool]]) -> Tuple[Finding, ...]:
    """One record per ``finding_id``, the earliest; a report copy of a result-read finding is dropped."""
    def text_key(f: Finding) -> Tuple[int, str, str]:
        return (f.pr_number, f.seat, _normalised(f.text))

    with_path = {text_key(f) for f, from_report in found if not from_report and f.file_path}
    unique: Dict[str, Finding] = {}
    for finding, from_report in found:
        if not (from_report and text_key(finding) in with_path):
            unique.setdefault(finding.finding_id, finding)
    return tuple(unique.values())


def read_review_findings(project_id: str, *, data_dir: Optional[Path] = None) -> ReviewFindings:
    """The blocking review findings of one project (ADR-007: only rows that name exactly ``project_id``).

    ``ledger_bad_line`` counts every unparseable ledger line, since such a line
    cannot be attributed to a project. ``ledger_absent`` marks a store without a ledger.
    """
    if not project_id:
        raise ValueError("project_id is required")
    state_dir = review_rounds.store_state_dir(data_dir)
    data_dir = Path(data_dir).expanduser() if data_dir is not None else review_rounds.store_data_dir()
    ledger = review_rounds.read_ledger(review_rounds.ledger_path(state_dir / "review_gates"))
    counts: Counter = Counter({name: 0 for name in COUNT_NAMES})
    counts["ledger_absent"] += 0 if ledger.exists else 1
    counts["ledger_bad_line"] += len(ledger.bad)
    found: List[Tuple[Finding, bool]] = []
    for row in sorted(ledger.lines, key=lambda line: line.recorded_at):
        if (row.project_id == project_id and row.source == review_rounds.SOURCE_GATE
                and row.seat in SEATS and row.verdict == review_rounds.VERDICT_FAIL):
            found.extend(_row_findings(state_dir, data_dir, row, counts))
    findings = _deduplicated(found)
    counts["role_unknown"] = sum(1 for f in findings if f.role is None)
    return ReviewFindings(findings, dict(counts))
