"""Validator and booking rule for a severity calibration answer (ADR-102).

A reviewer that says ``fail`` while rating every finding below blocking is
asked back once. This module judges the answer; nothing here runs the re-ask.
Pure functions, no I/O.
"""

from __future__ import annotations

from typing import Any, Dict, List, NamedTuple, Optional, Sequence, Tuple

import secret_patterns

#: Mirrors the split in ``gate_artifacts._classify_findings`` (a test pins it).
BLOCKING_SEVERITIES = frozenset({"error", "blocking", "critical", "high"})
ADVISORY_SEVERITIES = frozenset({
    "warning", "warn", "medium", "low", "minor", "info", "note", "nit", "suggestion", "advisory",
})
KNOWN_SEVERITIES = BLOCKING_SEVERITIES | ADVISORY_SEVERITIES

REFUSAL_EMPTY = "empty_answer"
REFUSAL_DROPPED = "finding_dropped"
REFUSAL_ADDED = "finding_added"
REFUSAL_MALFORMED = "malformed_answer"
REFUSAL_UNKNOWN_SEVERITY = "unknown_severity"


class Validation(NamedTuple):
    """``findings`` is set when the answer is valid, ``reason`` when it is refused."""

    findings: Optional[List[Dict[str, Any]]]
    reason: Optional[str]


class Booking(NamedTuple):
    outcome: str  # "fail" | "pass" | "unavailable"
    findings: List[Dict[str, Any]]
    reason: str
    record: Dict[str, Any]


def redact_findings(findings: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Copy of the findings with secret-shaped values masked in the text fields."""
    out: List[Dict[str, Any]] = []
    for f in findings:
        if not isinstance(f, dict):
            out.append(f)  # type: ignore[arg-type]  # kept as is; the validator refuses it
            continue
        c = dict(f)
        for key in ("file_path", "message"):
            if isinstance(c.get(key), str):
                c[key] = secret_patterns.mask(c[key])
        out.append(c)
    return out


def _identity(f: Any) -> Optional[Tuple[str, str, str]]:
    """(file_path, line, message) of a redacted finding; None when not a dict."""
    if not isinstance(f, dict):
        return None
    return (str(f.get("file_path", "")), str(f.get("line", "")), str(f.get("message", "")))


def _severity(f: Dict[str, Any]) -> Optional[str]:
    raw = f.get("severity")
    if not isinstance(raw, str):
        return None
    sev = raw.strip().lower()
    return sev if sev in KNOWN_SEVERITIES else None


def validate_calibration_answer(original: Any, answer: Any) -> Validation:
    """Valid only for the same finding set, one to one; only severity may differ."""
    if not isinstance(answer, list) or not answer:
        return Validation(None, REFUSAL_EMPTY)
    if not isinstance(original, list) or not original:
        return Validation(None, REFUSAL_MALFORMED)
    orig_r, ans_r = redact_findings(original), redact_findings(answer)
    o_ids, a_ids = [_identity(f) for f in orig_r], [_identity(f) for f in ans_r]
    if None in o_ids or None in a_ids:
        return Validation(None, REFUSAL_MALFORMED)
    pending: Dict[Tuple[str, str, str], List[int]] = {}
    for i, ident in enumerate(a_ids):
        pending.setdefault(ident, []).append(i)  # type: ignore[arg-type]
    validated: List[Dict[str, Any]] = []
    for f, ident in zip(original, o_ids):
        slots = pending.get(ident)  # type: ignore[arg-type]
        if not slots:
            return Validation(None, REFUSAL_DROPPED)
        sev = _severity(answer[slots.pop(0)])
        if sev is None:
            return Validation(None, REFUSAL_UNKNOWN_SEVERITY)
        validated.append({**f, "severity": sev})
    if any(pending.values()):
        return Validation(None, REFUSAL_ADDED)
    return Validation(validated, None)


def _record(original_verdict: Any, attempted: bool, result: str) -> Dict[str, Any]:
    return {"original_verdict": original_verdict, "reask_attempted": attempted, "reask_result": result}


def book_calibration(
    original_verdict: Any, original_findings: Sequence[Dict[str, Any]], validation: Optional[Validation],
) -> Booking:
    """What the seat books for a calibration answer; never a pass without a validated answer."""
    originals = list(original_findings)
    if not isinstance(validation, Validation):
        return Booking("unavailable", originals, "calibration_not_run", _record(original_verdict, False, "not_run"))
    if validation.findings is None or validation.reason:
        reason = validation.reason or "unknown"
        return Booking("unavailable", originals, f"calibration_refused:{reason}",
                       _record(original_verdict, True, f"refused:{reason}"))
    if any(_severity(f) in BLOCKING_SEVERITIES for f in validation.findings):
        return Booking("fail", validation.findings, "calibration_raised_to_blocking",
                       _record(original_verdict, True, "raised_to_blocking"))
    if all(_severity(f) in ADVISORY_SEVERITIES for f in validation.findings):
        return Booking("pass", validation.findings, "calibration_confirmed_advisory",
                       _record(original_verdict, True, "confirmed_advisory"))
    return Booking("unavailable", originals, "calibration_refused:unknown_severity",
                   _record(original_verdict, True, "refused:unknown_severity"))
