"""The seat's half of ADR-102: ask the reviewer back once and book the validated answer.

``calibration_answer`` judges an answer; this module decides when to ask, keeps
the attempt on disk before the provider call (a restart never asks twice) and
composes what the booking writes. The provider call is the caller's ``ask``.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import atomic_io
import calibration_answer as ca
import final_answer_verdict
import gate_prompt
import gate_status
import review_rounds
import secret_patterns
import state_writer

logger = logging.getLogger(__name__)

CALIBRATION_HEADING = "## Calibration (ADR-102)"
QUESTION = (
    "Above are your own findings, each rated by severity. Does any of them block the merge? "
    "Answer with the same findings, unchanged except for severity, in the same verdict block "
    'format as your review: ```json {"verdict": "pass" or "fail", "findings": [...]} ```'
)


REASON_INSTRUCTIONS_CHANGED = "instructions_changed"

#: Re-asks whose run booked no round (no verdict); the weekly report counts them from here.
UNAVAILABLE_LEDGER = "calibration_unavailable.ndjson"
UNAVAILABLE_SCHEMA = 1


class InstructionsChanged(RuntimeError):
    """Raised by ``ask`` before any provider call: the reviewer's instruction files were altered (OI-3226)."""


def book_unavailable_line(
    review_gates_dir: Path, *, gate: str, pr: Any, request_payload: Dict[str, Any], record: Dict[str, Any],
    reason: str = "",
) -> bool:
    """Append the report's line for a re-ask without a round, once per execution; False when it did not land."""
    path = Path(review_gates_dir) / UNAVAILABLE_LEDGER
    try:
        line = {
            "schema": UNAVAILABLE_SCHEMA,
            "project_id": review_rounds.store_project_id(review_gates_dir),
            "gate": gate,
            "seat": review_rounds.payload_seat(gate, request_payload),
            "pr": pr,
            "head_sha": str(request_payload.get("commit_sha") or ""),
            "execution_id": str(request_payload.get(gate_status.EXECUTION_ID_FIELD) or ""),
            "recorded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "calibration": record,
            "no_verdict_reason": reason,
        }
        state_writer.append_locked(path, line, skip_if=lambda content: _holds_execution(content, line))
    except (OSError, TypeError, ValueError) as exc:
        logger.warning("calibration line not written to %s: %s", path, exc)
        return False
    return True


def _holds_execution(content: bytes, line: Dict[str, Any]) -> bool:
    """Is this execution's line in the ledger already? A line without an execution id matches none."""
    key = ("project_id", "seat", "execution_id")
    for raw in content.splitlines():
        try:
            row = json.loads(raw)
        except ValueError:
            continue  # a torn line proves nothing about this execution; the report names it
        if line["execution_id"] and isinstance(row, dict) and all(row.get(k) == line[k] for k in key):
            return True
    return False


def is_calibration_case(canonical_verdict: str, findings: List[Dict[str, Any]], parsed: bool,
                        blocking: List[Dict[str, Any]]) -> bool:
    """A fail or blocked verdict over at least one finding, none of them blocking."""
    return bool(parsed and canonical_verdict in ("fail", "blocked") and findings and not blocking)


def build_prompt(findings: List[Dict[str, Any]]) -> str:
    """The re-ask: the redacted findings as untrusted data, then the one question."""
    data = json.dumps(ca.redact_findings(findings), indent=2, ensure_ascii=False)
    return f"{gate_prompt.wrap_untrusted_diff(data, max_chars=0)}\n\n{QUESTION}\n"


def attempt_path(state_dir: Path, gate: str, pr_ref: str, head_sha: str) -> Path:
    """One file per seat, PR and head; named by a hash so no id reaches a path join."""
    key = hashlib.sha256("\0".join((gate, pr_ref, head_sha)).encode("utf-8")).hexdigest()[:32]
    return Path(state_dir) / "review_gates" / "calibration" / f"{key}.json"


def _read_attempt(path: Path) -> Optional[Dict[str, Any]]:
    """None when there is no attempt; a corrupt file reads as an attempt without a result."""
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"reask_attempted": True, "reask_result": None}
    return data if isinstance(data, dict) else {"reask_attempted": True, "reask_result": None}


def calibrate(
    *, path: Path, execution_id: Any, original_verdict: Any, findings: List[Dict[str, Any]],
    ask: Callable[[str], str], read_findings: Callable[[str], List[Dict[str, Any]]],
) -> ca.Booking:
    """Ask once and book; never a pass without a validated answer.

    The attempt is written before ``ask`` runs. An attempt found without a result
    (a restart) is never asked again: it books ``calibration_refused:unknown``
    and closes the attempt, so the next fresh run of the seat may ask. Read, call and
    write run under one lock on the attempt file (OI-3216), so two concurrent calls
    for one execution make one provider call and the second returns the booking.
    """
    with atomic_io.slot_lock(path):
        return _calibrate_locked(
            path=path, execution_id=execution_id, original_verdict=original_verdict,
            findings=findings, ask=ask, read_findings=read_findings)


def _calibrate_locked(
    *, path: Path, execution_id: Any, original_verdict: Any, findings: List[Dict[str, Any]],
    ask: Callable[[str], str], read_findings: Callable[[str], List[Dict[str, Any]]],
) -> ca.Booking:
    verdict = secret_patterns.mask(str(original_verdict).strip())
    attempt = {"execution_id": execution_id, "reask_attempted": True}
    prior = _read_attempt(path)
    done = _stored_booking(prior, execution_id)
    if done is not None:
        return done  # asked once per execution: the persisted booking, no second provider call
    if prior is not None and prior.get("reask_result") is None:
        booking = ca.book_calibration(verdict, findings, ca.Validation(None, "unknown"))
        _write(path, {**attempt, "reask_result": "unknown", "booking": booking._asdict()})
        return booking
    try:
        atomic_io.atomic_write_json(path, {**attempt, "reask_result": None})
        validation = ca.validate_calibration_answer(findings, read_findings(ask(build_prompt(findings))))
    except InstructionsChanged as exc:
        logger.warning("calibration re-ask refused (%s): %s", REASON_INSTRUCTIONS_CHANGED, exc)
        booking = _instructions_changed_booking(verdict, findings)
        _write(path, {**attempt, "reask_result": booking.record["reask_result"], "booking": booking._asdict()})
        return booking
    except Exception as exc:  # the re-ask failed: booked as not run, never as a pass
        logger.warning("calibration re-ask not run (%s): %s", type(exc).__name__, exc)
        validation = None
    booking = ca.book_calibration(verdict, findings, validation)
    _write(path, {**attempt, "reask_result": booking.record["reask_result"], "booking": booking._asdict()})
    return booking


def _instructions_changed_booking(verdict: str, findings: List[Dict[str, Any]]) -> ca.Booking:
    """The calibration is unavailable and nothing was asked; the first run's result is booked as it stands."""
    record = {"original_verdict": verdict, "reask_attempted": False,
              "reask_result": f"refused:{REASON_INSTRUCTIONS_CHANGED}"}
    return ca.Booking("unavailable", list(findings), REASON_INSTRUCTIONS_CHANGED, record)


def keeps_first_result(booking: ca.Booking) -> bool:
    """True only for the refusal that leaves the first run's result in place."""
    return booking.outcome == "unavailable" and booking.reason == REASON_INSTRUCTIONS_CHANGED


def books_unavailable(booking: Optional[ca.Booking]) -> bool:
    """True when the booking replaces the run's result with ``unavailable``."""
    return booking is not None and booking.outcome == "unavailable" and not keeps_first_result(booking)


def _stored_booking(prior: Optional[Dict[str, Any]], execution_id: Any) -> Optional[ca.Booking]:
    """The booking a completed attempt of this execution persisted; None when there is none."""
    stored = (prior or {}).get("booking")
    if not isinstance(stored, dict) or prior.get("execution_id") != execution_id:
        return None
    try:
        booking = ca.Booking(**stored)
    except TypeError:
        return None
    ok = booking.outcome in ("fail", "pass", "unavailable") and isinstance(booking.findings, list)
    return booking if ok and isinstance(booking.record, dict) else None


def _write(path: Path, payload: Dict[str, Any]) -> None:
    try:
        atomic_io.atomic_write_json(path, payload)
    except OSError as exc:  # an open attempt only makes a restart book unavailable
        logger.warning("calibration attempt not closed on disk: %s", exc)


def apply_booking(booking: Optional[ca.Booking], findings: List[Dict[str, Any]], raw_verdict: Any) -> tuple:
    """``(findings, raw_verdict)`` the artifact writer books for a fail or pass booking; no booking, no change."""
    if booking is None:
        return findings, raw_verdict
    if booking.outcome == "pass":
        return booking.findings, "pass"
    return (booking.findings, raw_verdict) if booking.outcome == "fail" else (findings, raw_verdict)


def with_section(report_text: str, booking: Optional[ca.Booking]) -> str:
    """The report with the calibration section, whose last verdict block is the booked outcome."""
    if booking is None:
        return report_text
    if keeps_first_result(booking):  # no verdict block of its own: the first run's stays the report's last
        note = (f"{CALIBRATION_HEADING}\n\n- re-ask result: `{booking.record['reask_result']}`\n"
                "- the first run's result stands; no re-ask was sent\n")
        return final_answer_verdict.with_recovered_section(report_text, note)
    block = json.dumps({"verdict": booking.outcome, "findings": booking.findings}, indent=2, ensure_ascii=False)
    rec = booking.record
    section = "\n".join([
        CALIBRATION_HEADING, "",
        f"- original verdict: `{rec['original_verdict']}`",
        f"- re-ask result: `{rec['reask_result']}`",
        f"- booked outcome: `{booking.outcome}`", "",
        "```json", block.replace("`", "\\u0060"), "```", "",
    ])
    return final_answer_verdict.with_recovered_section(report_text, section)
