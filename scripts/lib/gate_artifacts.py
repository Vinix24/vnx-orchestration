"""Artifact materialization for gate execution.

Extracted from gate_runner.py. Depends on gate_recorder for failure recording.
Codex output parsing is delegated to codex_parser.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

from governance_receipts import utc_now_iso
import calibration_answer
import final_answer_verdict
import gate_calibration
import review_rounds
import gate_depth
import gate_recorder
import gate_status
from failure_classification import VERDICT_ENTRY_PREFIX, VERDICT_WITHOUT_FINDINGS
from gate_lane_contract import canonical_review_verdict
from gate_outcome import GateOutcome, GateRequest, commit_gate_outcome
from review_report_counts import advisory_record_fields, notice_section, split_prescan_notices
from final_prompt_integrity import final_prompt_sha_for_dispatch
from codex_parser import (
    VERDICT_READABLE_BINARIES,
    extract_verdict_block,
    parse_codex_findings,
    _normalize_findings,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Contract hash
# ---------------------------------------------------------------------------


def _compute_contract_hash(request_payload: Dict[str, Any], gate: str) -> str:
    """Derive a 16-hex contract hash from prompt or gate metadata."""
    if request_payload.get("contract_hash"):
        return request_payload["contract_hash"]
    if "prompt" in request_payload:
        return hashlib.sha256(
            request_payload["prompt"].encode("utf-8")
        ).hexdigest()[:16]
    fallback = json.dumps({
        "gate": gate,
        "branch": request_payload.get("branch", ""),
        "changed_files": sorted(request_payload.get("changed_files", [])),
    }, sort_keys=True)
    return hashlib.sha256(fallback.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Report formatting
# ---------------------------------------------------------------------------


def _format_findings_section(
    blocking: List[Dict[str, Any]], advisory: List[Dict[str, Any]]
) -> str:
    """Render the normalized findings block closure_verifier's indicator scan reads.

    Kept separate from the raw ``## Gate Output`` tool transcript that follows
    it: that transcript is the reviewer's read material (tool calls, contents
    of files it inspected while working) and can contain the literal
    substrings the scan looks for — a ``blocking:`` parameter name, a
    ``severity: blocking`` string literal — in code the reviewer merely read,
    never in its verdict (OI-1394). Only this section is ever counted.
    """
    advisory, notices = split_prescan_notices(advisory)
    lines = ["## Findings", "", f"Blocking count: {len(blocking)}", f"Advisory count: {len(advisory)}"]
    if notices:
        lines.append(f"Pre-scan notices: {len(notices)}")
    if blocking:
        lines.append("")
        lines.append("### Blocking")
        lines.append("")
        for finding in blocking:
            message = finding.get("message", "") if isinstance(finding, dict) else str(finding)
            severity = finding.get("severity", "") if isinstance(finding, dict) else ""
            # Omit the parenthetical when severity is literally "blocking" —
            # it would otherwise also match the `severity:\s*blocking`
            # pattern, double-counting a single finding as two indicators.
            suffix = f" (original severity: {severity})" if severity and severity != "blocking" else ""
            lines.append(f"- [BLOCKING] {message}{suffix}")
    if advisory:
        lines.append("")
        lines.append("### Advisory")
        lines.append("")
        for finding in advisory:
            message = finding.get("message", "") if isinstance(finding, dict) else str(finding)
            severity = finding.get("severity", "warning") if isinstance(finding, dict) else "warning"
            lines.append(f"- {message} (severity: {severity})")
    if notices:
        lines += notice_section(notices)
    return "\n".join(lines)


def format_report(
    gate: str,
    stdout: str,
    request_payload: Dict[str, Any],
    blocking: Optional[List[Dict[str, Any]]] = None,
    advisory: Optional[List[Dict[str, Any]]] = None,
    reclassification: Optional[str] = None,
) -> str:
    """Format gate output as a normalized headless report.

    ``reclassification`` (ADR-080 besluit 1) is the writer-made Herclassificatie
    section (:func:`_reclassification_section`), placed ahead of the raw output
    so the report reader of besluit 2 finds it in the writer's part only.

    When ``blocking``/``advisory`` are not None (i.e. this gate's output
    actually carried the shared verdict-block shape — see OI-1763 above), a
    normalized ``## Findings`` section is written ahead of the raw
    tool-output dump. See ``_format_findings_section`` for why the scan must
    never see the raw transcript. A gate whose output carried no verdict
    block gets no such section, so closure_verifier falls back to its prior
    full-content scan — unchanged behavior for that run.
    """
    pr_ref = request_payload.get("pr_id") or str(request_payload.get("pr_number", ""))
    branch = request_payload.get("branch", "")
    lines = [
        f"# {gate} — Headless Gate Report",
        "",
        f"**PR**: {pr_ref}",
        f"**Branch**: {branch}",
        f"**Gate**: {gate}",
        f"**Generated**: {utc_now_iso()}",
        "",
        "---",
        "",
    ]
    if blocking is not None or advisory is not None:
        lines.append(_format_findings_section(blocking or [], advisory or []))
        lines.append("")
    if reclassification:
        lines.extend([reclassification, ""])
    if tests := gate_depth.reviewer_tests(gate_depth.measure_execution_depth(stdout))[0]:
        lines.extend([tests, ""])
    lines.extend([
        "## Gate Output",
        "",
        stdout.strip() if stdout.strip() else "(no output)",
        "",
    ])
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Artifact materialization (GATE-11/12)
# ---------------------------------------------------------------------------


def _validate_report_file(report_file: Path) -> Optional[str]:
    """Return error detail string if report is missing/empty, else None."""
    if not report_file.exists() or report_file.stat().st_size == 0:
        return "Report file is empty or missing after write"
    return None


def _validate_content(stdout: str) -> Optional[Tuple[str, str]]:
    """Return (reason, reason_detail) if content is too sparse, else None."""
    stripped = stdout.strip()
    content_lines = [ln for ln in stripped.splitlines() if ln.strip()] if stripped else []
    if len(content_lines) < 3 and stripped != "(no output)":
        return (
            "empty_review_content",
            f"Gate output has only {len(content_lines)} substantive line(s); expected review content",
        )
    return None


def _classify_findings(
    findings: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Split findings into (blocking, advisory) by severity."""
    blocking: List[Dict[str, Any]] = []
    advisory: List[Dict[str, Any]] = []
    for finding in findings:
        severity = str(finding.get("severity", "")).lower()
        if severity in {"error", "blocking", "critical", "high"}:
            blocking.append(finding)
        else:
            advisory.append(finding)
    return blocking, advisory



def _with_verdict_entry(
    findings: List[Dict[str, Any]], canonical_verdict: str, raw_verdict: Any,
) -> List[Dict[str, Any]]:
    """Let the verdict VALUE decide the outcome (OI-1938).

    The booking derives pass/fail from finding severities alone. A ``fail`` or
    ``blocked`` verdict (``revise`` reads as ``fail``) whose findings sit all
    below a blocking severity would book a PASS. Add ONE explicit blocking entry
    then, so the record, the report's findings section and ``is_pass`` agree with
    what the reviewer decided. A ``pass``, and a rejection that already carries a
    blocking finding, are returned unchanged. The model's own findings and
    severities are never rewritten.
    """
    if canonical_verdict not in ("fail", "blocked"):
        return findings
    blocking, _advisory = _classify_findings(findings)
    if blocking:
        return findings
    count = len(findings)
    detail = (
        f"{count} finding(s), none at a blocking severity" if count
        else "the reviewer wrote no findings"
    )
    entry = {
        "severity": "error",
        "message": (
            f"{VERDICT_ENTRY_PREFIX}: verdict {str(raw_verdict).strip()!r} read as "
            f"{canonical_verdict}; {detail}"
        ),
        "file_path": "",
        "line": 0,
    }
    return [*findings, entry]


def is_verdict_without_findings(findings: List[Dict[str, Any]], canonical_verdict: str) -> bool:
    """ADR-080 besluit 1: a ``fail`` or ``blocked`` with zero findings of ANY severity.

    Such a run is booked ``unavailable`` with reason ``verdict_without_findings``
    instead of getting the synthetic line of :func:`_with_verdict_entry`. One
    finding, advisory included, keeps that line and the ``fail`` (OI-1938).
    """
    return canonical_verdict in ("fail", "blocked") and isinstance(findings, list) and not findings


def _reclassification_section(raw_verdict: Any, execution_id: Any) -> str:
    """The writer-made Herclassificatie section: raw verdict, reason and the record's ``execution_id``.

    A request without a minted id writes ``(none)``: the report reader of
    ADR-080 besluit 2 then finds no matching id and the report keeps blocking
    the head, which is the fail-closed answer for an unidentifiable run.
    """
    from closure_verifier import RECLASSIFICATION_HEADING  # deferred: a heavy module, one constant

    shown = execution_id if gate_status.is_execution_id(execution_id) else "(none)"
    return "\n".join([
        RECLASSIFICATION_HEADING, "",
        f"execution_id: {shown}",
        f"raw_verdict: {str(raw_verdict).strip()!r}",
        f"reason: {VERDICT_WITHOUT_FINDINGS}",
    ])


def _booked_findings(
    findings: List[Dict[str, Any]], canonical_verdict: str, raw_verdict: Any, findings_parsed: bool,
) -> Tuple[List[Dict[str, Any]], bool]:
    """``(findings to book, reclassified)``: ADR-080 besluit 1 before OI-1938.

    A rejection with zero findings is absence, booked ``unavailable`` with its
    findings left empty; only a rejection with at least one finding gets the
    synthetic line of :func:`_with_verdict_entry`.
    """
    if findings_parsed and is_verdict_without_findings(findings, canonical_verdict):
        return findings, True
    return _with_verdict_entry(findings, canonical_verdict, raw_verdict), False


def _section_if(reclassified: bool, raw_verdict: Any, request_payload: Dict[str, Any]) -> Optional[str]:
    """The Herclassificatie section of a reclassified run, naming the request's ``execution_id``; else ``None``."""
    if not reclassified:
        return None
    return _reclassification_section(raw_verdict, request_payload.get(gate_status.EXECUTION_ID_FIELD))


def _reclassify_payload(result_payload: Dict[str, Any], gate: str, raw_verdict: Any) -> None:
    """Turn a completed payload into the ``unavailable`` record of ADR-080 besluit 1."""
    result_payload.update(
        status="unavailable",
        reason=VERDICT_WITHOUT_FINDINGS,
        reason_detail=(
            f"verdict {str(raw_verdict).strip()!r} with zero findings of any severity: no "
            "statement anyone can act on, booked as absence (ADR-080 besluit 1)"
        ),
        summary=f"{gate} {VERDICT_WITHOUT_FINDINGS} — NOT a verdict",
        raw_verdict=str(raw_verdict).strip(),
        required_reruns=[gate],
    )


def _verdict_is_required(gate: str) -> bool:
    """Whether a run of *gate* that wrote no verdict is refused instead of booked.

    Decided on the provider registry, never on a gate name (OI-1763): a name
    check here is the defect that left glm_gate/kimi_gate/deepseek_gate without
    their findings. Two structural cases carry the contract AND an output the
    reader can see:

    - ``harness_lane``: the governed dispatcher hands back the lane's report as
      text, which :func:`extract_verdict_block` reads fenced or bare.
    - ``path_binary`` on a provider in :data:`VERDICT_READABLE_BINARIES`: today
      that is the ``codex`` binary, whose ``exec --json`` stream the reader
      unwraps. A second gate registered on that binary is covered without an edit
      here, because what makes the guard sound is the provider's output format.

    Everything else is outside it, and each for a reason. gemini_review is a
    path_binary gate on a binary the reader cannot unwrap (its verdict would read
    as ``{}``), so refusing it would book a good review as `unavailable`.
    claude_github_optional, ci_gate and wiring_gate run on ``gh``: what they book
    is read from GitHub, and this runner asks no model for a verdict block. An
    unregistered gate is not covered either; the runner refuses it earlier
    (OI-1490).
    """
    provider = gate_recorder.resolve_gate_provider(gate)
    if provider is None:
        return False
    kind, binary = provider
    if kind == gate_recorder.GATE_PROVIDER_HARNESS_LANE:
        return True
    return kind == gate_recorder.GATE_PROVIDER_PATH_BINARY and binary in VERDICT_READABLE_BINARIES


class _Verdict(NamedTuple):
    """What one gate run's output says, read with the gate's own reader."""

    findings: List[Dict[str, Any]]
    residual_risk: str
    parsed: bool
    raw_verdict: Any


def _verdict_from_block(verdict_block: Dict[str, Any]) -> _Verdict:
    """The booking fields of a verdict object ``extract_verdict_block`` returned."""
    if not verdict_block:
        return _Verdict([], "", False, None)
    return _Verdict(
        _normalize_findings(verdict_block.get("findings") or []),
        verdict_block.get("residual_risk") or "",
        True,
        verdict_block.get("verdict"),
    )


def _read_verdict(gate: str, stdout: str) -> _Verdict:
    """Read the verdict a gate run wrote, with the reader every gate shares.

    OI-1763: every gate contract asks for the SAME shared shape: a JSON object
    with a "verdict" key, asked for in a fenced ```json block (VERDICT_CONTRACT
    for glm_gate/kimi_gate/deepseek_gate, _REVIEWER_VERDICT_TEMPLATE for
    codex_gate/gemini_review, both in gate_lane_contract.py/gate_runner.py) and
    read fenced or bare. Before that fix, ONLY codex_gate's branch ever set
    findings_parsed=True — glm_gate/kimi_gate/deepseek_gate booked
    findings=[]/residual_risk="" unconditionally, even when their report carried
    a real verdict block, because their result was gated on the gate's NAME
    rather than on whether it actually produced the contract's shape.
    extract_verdict_block is the poort-agnostic reader of that shared shape
    (codex_parser.py), used for every gate so a verdict lands in the result
    record whenever a gate's output actually carries one.

    codex_gate goes through parse_codex_findings, which reads the verdict with
    extract_verdict_block: the SAME reader the OI-1770 guard asks whether the run
    wrote one (OI-1786). Booking and guard used to read the stream with two
    different rules and could disagree about the verdict, so a `fail` could land
    in the record as a `completed` run with no blockers. What stays
    codex-specific is the fallback for a run in which that reader finds no
    verdict: the markdown-bullet heuristic (_extract_findings_from_text) for a
    model that skips the JSON. That is a genuine per-provider parsing quirk, not
    a contract property, so it stays scoped to codex and never fires for another
    gate (repeating it elsewhere would be a new instance of the defect OI-1763
    removed). It does not rescue a run that wrote no verdict at all: the OI-1770
    guard refuses that run before anything is booked.
    """
    if gate != "codex_gate":
        return _verdict_from_block(extract_verdict_block(stdout))
    parsed = parse_codex_findings(stdout)
    verdict_obj = parsed.get("verdict")
    return _Verdict(
        parsed["findings"],
        parsed.get("residual_risk", "") or "",
        True,
        verdict_obj.get("verdict") if isinstance(verdict_obj, dict) else None,
    )


def _recover_from_final_answer(
    stdout: str, request_payload: Dict[str, Any], final_answer_dir: Path,
) -> final_answer_verdict.FinalAnswerVerdict:
    """The verdict of a harness-lane run's final answer, when its report carries none (R6, OI-2039).

    Read with ``extract_verdict_block``, the reader this surface uses for the
    report itself, and bound to the run's own dispatch id and head sha (the
    request's ``commit_sha``). ``final_answer_verdict.recover_verdict`` applies
    the failed-run precedence: *stdout* is the lane's own report, so its
    deadline mark, ``failure_reason`` and ``exit_code`` are read from it.
    """
    return final_answer_verdict.recover_verdict(
        final_answer_dir,
        str(request_payload.get("dispatch_id") or ""),
        report_text=stdout,
        parse=_final_answer_review_verdict,
        head_sha=str(request_payload.get("commit_sha") or ""),
    )


def _final_answer_review_verdict(text: str) -> Optional[Dict[str, Any]]:
    """A PR-review verdict in a final answer, or None.

    ``extract_verdict_block`` reads a written object anywhere, also inside a
    ``vnx-plan-verdict`` fence, whose ``"verdict": "pass"`` it would take for a
    review verdict. Fences labelled anything but json are left out first, so a
    PR-review seat never books a plan verdict
    (``final_answer_verdict.without_foreign_fences``).
    """
    return extract_verdict_block(final_answer_verdict.without_foreign_fences(text)) or None


def _refuse_without_verdict(
    gate: str, pr_number: Optional[int], pr_id: str, stdout: str,
    duration_seconds: float, request_payload: Dict[str, Any],
    requests_dir: Path, results_dir: Path,
    recovery: Optional[final_answer_verdict.FinalAnswerVerdict],
    calibration_record: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Book a run that wrote no verdict as ``unavailable`` (OI-1767, OI-1770).

    "validation_failed" (not a bespoke "no_verdict_block" reason): the new
    reason would need registering in gate_recorder.EXECUTION_FAILURE_REASONS to
    book `unavailable` instead of `failed`. "validation_failed" is already
    registered there and already covers "the gate's output failed a validation
    check", so it lands on `unavailable`, never `failed`. The specific cause
    lives in reason_detail, greppable via its "no_verdict_block:" prefix.

    R6: when the final answer was consulted and gave no verdict, the detail
    says why after the original text, so an operator sees whether the run was
    refused, carried none, or left nothing to read.
    """
    logger.warning(
        "gate_artifacts: REFUSING a %s run with no parseable verdict block "
        "pr=%s — model produced %d char(s) of output but never wrote a "
        "structured verdict",
        gate, pr_id or pr_number, len(stdout),
    )
    detail = (
        "no_verdict_block: gate output has no JSON object with a "
        '"verdict" of pass, fail or blocked, fenced or bare: the '
        "model produced text but never wrote a structured verdict "
        f"({len(stdout)} char(s) of output)"
    )
    if recovery is not None:
        detail = f"{detail}; {recovery.note()}"
    extra = _count_uncounted(
        calibration_record, "no_verdict_block", gate=gate, pr_number=pr_number, pr_id=pr_id,
        request_payload=request_payload, results_dir=results_dir,
    )
    return gate_recorder.record_failure(
        gate=gate, pr_number=pr_number, pr_id=pr_id,
        result={
            "reason": "validation_failed",
            "reason_detail": detail,
            "duration_seconds": duration_seconds,
            "partial_output_lines": len(stdout.splitlines()),
            "runner_pid": os.getpid(),
        },
        request_payload=request_payload,
        requests_dir=requests_dir,
        results_dir=results_dir,
        extra=extra or None,
    )


def _stamp_verdict_source(
    result_payload: Dict[str, Any], raw_verdict: Any,
    recovery: Optional[final_answer_verdict.FinalAnswerVerdict],
) -> None:
    """Record where the booked verdict came from (R6): the report, or the final answer.

    A verdict recovered from the final answer is still a live run's verdict, so
    ``evidence_source`` stays ``live``: the forge publisher reads any other
    value as a verdict not produced by a run against this head.
    """
    if recovery is not None and recovery.recovered:
        result_payload["verdict_source"] = final_answer_verdict.VERDICT_SOURCE_FINAL_ANSWER
        result_payload["evidence_source"] = "live"
    elif raw_verdict is not None:
        result_payload["verdict_source"] = final_answer_verdict.VERDICT_SOURCE_REPORT


def _write_pipeline_sidecar(
    reports_dir: Path, result_payload: Dict[str, Any], real_dispatch_id: str,
    gate: str, pr_number: Optional[int], pr_id: str,
) -> None:
    """Write the JSON sidecar to report_pipeline/ for intelligence DB ingestion (OI-1066)."""
    try:
        sidecar = {
            "dispatch_id": real_dispatch_id or f"gate-{gate}-pr-{pr_number if pr_number is not None else pr_id}",
            "gate": gate,
            "pr_id": pr_id,
            "pr_number": pr_number,
            "status": result_payload["status"],
            "findings": result_payload["findings"],
            "blocking_findings": result_payload["blocking_findings"],
            "advisory_findings": result_payload["advisory_findings"],
            "contract_hash": result_payload["contract_hash"],
            "report_path": result_payload["report_path"],
            "duration_seconds": result_payload["duration_seconds"],
            "source": "gate_runner",
            "recorded_at": result_payload["recorded_at"],
        }
        sidecar_dir = reports_dir.parent / "state" / "report_pipeline"
        sidecar_dir.mkdir(parents=True, exist_ok=True)
        sidecar_path = sidecar_dir / f"gate-{gate}-pr-{pr_number or pr_id}.json"
        sidecar_path.write_text(json.dumps(sidecar, indent=2), encoding="utf-8")
    except Exception as _exc:
        logger.warning("materialize_artifacts: sidecar write failed: %s", _exc)


def _emit_register_event(
    gate: str, canonical_verdict: str, blocking: List[Dict[str, Any]],
    real_dispatch_id: str, pr_number: Optional[int], pr_id: str,
) -> None:
    """Emit to the dispatch register (codex_gate only — best-effort).

    Prefer the explicit JSON verdict from codex output; fall back to
    severity-derivation.

    OI-1763 note: this name-check is NOT the same defect fixed in
    :func:`_read_verdict`. The dispatch register is a separate, codex-specific
    downstream system (emit_codex_gate_to_register has no equivalent for
    glm_gate/kimi_gate/deepseek_gate today — the elif below defers
    gemini_review/claude_github_optional register classification too),
    unrelated to findings/residual_risk landing in the result record.
    """
    if gate == "codex_gate":
        try:
            from gate_register_emit import emit_codex_gate_to_register
            # Trimmed and lowercased the way extract_verdict_block checks the
            # value: the dict it returns keeps the raw text, so " FAIL " clears
            # the guard as a fail and must register as one (OI-1786).
            if canonical_verdict == "pass":
                register_event = "gate_passed"
            elif canonical_verdict in ("fail", "blocked"):
                register_event = "gate_failed"
            else:
                register_event = "gate_passed" if not blocking else "gate_failed"
            emit_codex_gate_to_register(
                register_event,
                dispatch_id=real_dispatch_id,
                pr_number=pr_number,
                pr_id=pr_id,
                gate=gate,
            )
        except (ImportError, OSError) as e:
            logger.debug("Failed to emit gate register event: %s", e)
    elif gate in ("gemini_review", "claude_github_optional"):
        logger.info("materialize_artifacts: register classification deferred for gate=%s", gate)


def _cleanup_orphan_report(report_file: Path) -> None:
    """Best-effort removal of a report whose result record never landed."""
    try:
        report_file.unlink(missing_ok=True)
    except OSError:
        pass


def _write_result_record(
    results_dir: Path,
    gate: str,
    pr_number: Optional[int],
    pr_id: str,
    result_payload: Dict[str, Any],
    report_file: Path,
    request: Optional[GateRequest] = None,
    *,
    reclassified: bool = False,
) -> Optional[str]:
    """Write result JSON, its receipt and ``request``'s end in one commit (GE-4b); error detail or None.

    ``reclassified`` (ADR-080 besluit 1): the ``unavailable`` record of a
    rejection without findings books its own ``review_gate_result`` receipt
    (``gate_status: unavailable``, ``reason: verdict_without_findings``) in the
    same commit, through the undecided-receipt hook of ``commit_gate_outcome``.

    OI-1472: this was the last PRODUCTION writer of a
    ``review_gates/results/`` record still calling ``write_text`` directly,
    so the OI-1469/OI-1470 overwrite guard did not cover it. That matters
    even though the payload this writer builds — a decided verdict WITH
    ``contract_hash`` and ``report_path`` — is one the guard normally admits:

    1. A bare ``write_text`` is not atomic. A crash or a full disk mid-write
       leaves a torn file, which is exactly the unreadable-but-present shape
       ``gate_recorder._check_overwrite_guard`` refuses on. This writer could
       manufacture the corruption the guard exists to detect.
       :func:`gate_outcome.commit_gate_outcome` writes tmp + ``os.replace``.
    2. It also bypassed the read side, so it would overwrite a torn record
       left by something else instead of refusing to guess what it had been.

    A guard refusal is NOT an I/O failure and is reported as its own detail
    string. It deliberately does NOT orphan-clean the report: the
    pre-existing record stays on disk still pointing at its own report, and
    the fresh report is kept as evidence of what the refused run said.
    Deleting it would repeat the evidence loss this guard was built to stop.
    """
    result_file = gate_recorder.result_file_path(results_dir, gate, pr_number, pr_id)
    try:
        if result_file is None:
            raise ValueError("pr_number or pr_id required")
        json.loads(json.dumps(result_payload, indent=2))  # verify valid JSON (GATE-12 step 5)
        receipt_fields = {"reason": VERDICT_WITHOUT_FINDINGS} if reclassified else None
        _payload_on_disk, written = commit_gate_outcome(
            GateOutcome.from_record(
                gate, result_payload, pr_id=pr_id, downgraded=True, receipt_fields=receipt_fields,
            ),
            results_dir=results_dir, result_path=result_file, request=request,
            book_undecided_receipt=reclassified,
        )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        _cleanup_orphan_report(report_file)
        return f"Failed to write result record: {exc}"

    if not written:
        logger.warning(
            "gate_artifacts: result write REFUSED by the overwrite guard "
            "gate=%s pr=%s path=%s -- keeping the fresh report at %s as "
            "evidence of the refused run (OI-1472)",
            gate, pr_id or pr_number, result_file, report_file,
        )
        return (
            "Result write refused by the overwrite guard: an existing decided, "
            "evidenced verdict for this gate would have been downgraded"
        )

    if not result_file.exists():
        _cleanup_orphan_report(report_file)
        return "Result file missing after write"
    return None


def _stamp_run_settings(
    result_payload: Dict[str, Any], request_payload: Dict[str, Any], gate: str,
) -> None:
    """Stamp the settings a run was launched with from its request onto its result.

    OI-2288: a codex_gate run carries ``codex_launch``, the model and the
    reasoning effort ``gate_runner._build_gate_cmd`` launched codex with. Both
    land on the record, ``reasoning_effort`` next to ``model``, so the audit
    trail and an A/B measurement of the effort can read which run used which.
    The request names them under their own key because ``model`` on a codex
    request is an input to the next launch. ``gate_recorder.stamp_codex_launch``
    copies them, the same call ``gate_recorder.record_failure`` makes, so a
    run that timed out, stalled or was refused as degenerate carries them too.

    OI-1725: a harness-lane gate result must carry its provider/model, exactly
    like the standalone glm_gate.py/kimi_gate.py write path (the correct
    pr-1839-glm_gate.json). Before #1837 these fields were left unstamped on
    the gate_runner lane, so the record read provider=None/model=None and
    looked like a non-run. The provider comes from the registry; the model
    from the request payload the runner stamps before dispatching.

    OI-2066: so does ``timeout_seconds``, the lane deadline the runner applied
    (``gate_recorder.record_failure`` stamps the same field on a failure).
    A gate that is not a harness lane gets none of these three fields.
    """
    gate_recorder.stamp_codex_launch(result_payload, request_payload)
    provider_info = gate_recorder.resolve_gate_provider(gate)
    if provider_info is None or provider_info[0] != gate_recorder.GATE_PROVIDER_HARNESS_LANE:
        return
    result_payload["provider"] = request_payload.get("provider") or provider_info[1]
    result_payload["model"] = request_payload.get("model", "")
    if "timeout_seconds" in request_payload:
        result_payload["timeout_seconds"] = request_payload["timeout_seconds"]


def materialize_artifacts(
    *,
    gate: str,
    pr_number: Optional[int],
    pr_id: str,
    stdout: str,
    request_payload: Dict[str, Any],
    duration_seconds: float,
    requests_dir: Path,
    results_dir: Path,
    reports_dir: Path,
    final_answer_dir: Optional[Path] = None,
    calibration: Optional[calibration_answer.Booking] = None,
) -> Dict[str, Any]:
    """Atomic artifact materialization (GATE-11/12).

    Sequence: write report → verify → compute hash → write result → verify.
    On any failure, transitions to failed via gate_recorder.

    ``final_answer_dir`` (R6, OI-2039): the data dir whose event archive holds
    this run's final answer. Only the harness lane passes it
    (``gate_runner._run_harness_lane_path``, after it has booked every failed,
    cut-off and timed-out run). When the output carries no verdict block, the
    verdict of the run's final answer is booked instead, appended to the report
    at ``report_path`` and marked ``verdict_source: final_answer``. The subprocess
    strategy passes nothing and keeps its behaviour.
    """
    _fail = dict(
        gate=gate, pr_number=pr_number, pr_id=pr_id,
        request_payload=request_payload,
        requests_dir=requests_dir, results_dir=results_dir,
    )

    # OI-1725 guard, before ANY artifact is written: a harness-lane gate whose
    # dispatch-id is not gate-eigen would book the builder's own report as its
    # verdict. Refuse loudly — book `unavailable`, never a completed verdict.
    identity_error = gate_recorder.gate_dispatch_identity_error(
        gate, request_payload.get("dispatch_id"),
    )
    if identity_error:
        return _record_refused_run(
            gate, pr_number, pr_id, stdout, duration_seconds, request_payload,
            requests_dir, results_dir, "gate_dispatch_identity_invalid", identity_error, calibration_record=calibration and calibration.record,
        )

    report_path = request_payload.get("report_path", "")
    if not report_path:
        return _record_uncounted(
            calibration and calibration.record, **_fail, reason="artifact_materialization_failed",
            reason_detail="No report_path in request payload",
        )

    if gate_calibration.books_unavailable(calibration):
        return _book_unavailable_calibration(calibration, duration_seconds, **_fail)
    # Parsed ahead of the report write (not after, as previously) so the
    # normalized findings section can be embedded in the report itself,
    # separate from the raw tool-output dump (OI-1394). _read_verdict says
    # which reader each gate uses (OI-1763, OI-1786).
    verdict = _read_verdict(gate, stdout)
    # R6 (OI-2039): a harness-lane report without a verdict block may still
    # have its verdict in the run's final answer. Only a run that ended
    # normally gets it, read with this surface's own reader and bound to the
    # run's dispatch id and head (final_answer_verdict.recover_verdict).
    recovery, verdict = _recovered_verdict(stdout, request_payload, final_answer_dir, verdict, calibration)
    findings, residual_risk, findings_parsed, raw_verdict = verdict
    canonical_verdict = canonical_review_verdict(raw_verdict)
    findings, reclassified = _booked_findings(findings, canonical_verdict, raw_verdict, findings_parsed)
    blocking, advisory = _classify_findings(findings)

    report_file = Path(report_path)
    report_text = format_report(
        gate, stdout, request_payload, reclassification=_section_if(reclassified, raw_verdict, request_payload),
        blocking=blocking if findings_parsed else None,
        advisory=advisory if findings_parsed else None,
    )
    if recovery is not None and recovery.recovered:
        # One truth on disk: the door's agreement check (invariant 7) and the
        # forge publisher re-read this report. Composed before the one write,
        # so the report never exists without the verdict the record books.
        report_text = final_answer_verdict.with_recovered_section(report_text, final_answer_verdict.recovered_section(recovery, recovery.verdict))
    report_text = gate_calibration.with_section(report_text, calibration)  # ADR-037: the report's last verdict is the booked one
    try:
        report_file.parent.mkdir(parents=True, exist_ok=True)
        report_file.write_text(report_text, encoding="utf-8")
    except OSError as exc:
        return _record_uncounted(
            calibration and calibration.record, **_fail, reason="artifact_materialization_failed",
            reason_detail=f"Failed to write report: {exc}",
        )

    # GATE-11: validate atomically — cleanup orphan report on any validation failure
    file_err = _validate_report_file(report_file)
    content_err = None if file_err else _validate_content(stdout)
    if file_err or content_err:
        try:
            report_file.unlink(missing_ok=True)
        except OSError:
            pass
        if file_err:
            return _record_uncounted(
                calibration and calibration.record, **_fail, reason="artifact_materialization_failed", reason_detail=file_err,
            )
        return _record_uncounted(
            calibration and calibration.record, **_fail, reason=content_err[0], reason_detail=content_err[1],
        )
    return _refuse_or_book_run(
        gate=gate, pr_number=pr_number, pr_id=pr_id, stdout=stdout,
        request_payload=request_payload, duration_seconds=duration_seconds,
        requests_dir=requests_dir, results_dir=results_dir, reports_dir=reports_dir,
        _fail=_fail, report_file=report_file, findings=findings, blocking=blocking,
        advisory=advisory, residual_risk=residual_risk, raw_verdict=raw_verdict,
        canonical_verdict=canonical_verdict, recovery=recovery, reclassified=reclassified,
        calibration_record=calibration.record if calibration is not None else None,
    )


def _book_unavailable_calibration(
    calibration: calibration_answer.Booking, duration_seconds: float, *, gate: str,
    pr_number: Optional[int], pr_id: str, request_payload: Dict[str, Any], requests_dir: Path, results_dir: Path,
) -> Dict[str, Any]:
    """ADR-102: a re-ask that did not run or was refused books unavailable with its record, never completed."""
    extra = _count_uncounted(
        calibration.record, calibration.reason.partition(":")[0], gate=gate, pr_number=pr_number, pr_id=pr_id,
        request_payload=request_payload, results_dir=results_dir,
    )
    return gate_recorder.record_failure(
        gate=gate, pr_number=pr_number, pr_id=pr_id,
        result={"reason": calibration.reason.partition(":")[0], "reason_detail": calibration.reason,
                "duration_seconds": duration_seconds, "partial_output_lines": 0, "runner_pid": os.getpid()},
        request_payload=request_payload, requests_dir=requests_dir, results_dir=results_dir,
        extra=extra,
    )


def _count_uncounted(
    calibration_record: Optional[Dict[str, Any]], reason: str, *, gate: str, pr_number: Optional[int], pr_id: str,
    request_payload: Dict[str, Any], results_dir: Path,
) -> Dict[str, Any]:
    """Write the report's line for a re-ask that gets no round; returns what the record carries about it."""
    if not calibration_record:
        return {}
    extra: Dict[str, Any] = {"calibration": calibration_record}
    if not gate_calibration.book_unavailable_line(
        results_dir.parent, gate=gate, pr=pr_number if pr_number is not None else pr_id,
        request_payload=request_payload, record=calibration_record, reason=reason,
    ):
        extra["calibration_line"] = "failed"
    return extra


def _record_uncounted(
    calibration_record: Optional[Dict[str, Any]], *, reason: str, reason_detail: str, **run: Any,
) -> Dict[str, Any]:
    """:func:`gate_recorder.record_failure_simple` for a run whose re-ask must still be counted."""
    if not calibration_record:
        return gate_recorder.record_failure_simple(reason=reason, reason_detail=reason_detail, **run)
    extra = _count_uncounted(
        calibration_record, reason, **{k: v for k, v in run.items() if k != "requests_dir"})
    return gate_recorder.record_failure(
        result={"reason": reason, "reason_detail": reason_detail, "duration_seconds": 0.0,
                "partial_output_lines": 0, "runner_pid": os.getpid()},
        extra=extra, **run,
    )


def _calibration_of_result(
    calibration_record: Optional[Dict[str, Any]], result_payload: Dict[str, Any],
    request_payload: Dict[str, Any], results_dir: Path,
) -> Dict[str, Any]:
    """The calibration fields of a result about to be written; one that books no round is counted here."""
    if not calibration_record:
        return {}
    gate = result_payload["gate"]
    if review_rounds.line_from_payload(
        {**result_payload, "calibration": calibration_record}, gate=gate, project_id="",
    ) is not None:
        return {"calibration": calibration_record}
    return _count_uncounted(
        calibration_record, str(result_payload.get("reason") or result_payload["status"]), gate=gate,
        pr_number=result_payload["pr_number"], pr_id=result_payload["pr_id"],
        request_payload=request_payload, results_dir=results_dir,
    )


def _unless_round_landed(
    calibration_record: Optional[Dict[str, Any]], result_payload: Dict[str, Any], results_dir: Path,
) -> Optional[Dict[str, Any]]:
    """None when this run's round is in the ledger although its result write failed: it is counted there."""
    gates = results_dir.parent
    line = review_rounds.line_from_payload(
        result_payload, gate=result_payload["gate"], project_id=review_rounds.store_project_id(gates))
    if not calibration_record or line is None:
        return calibration_record
    try:
        booked = review_rounds.read_ledger(review_rounds.ledger_path(gates)).lines
    except review_rounds.RoundLedgerError as exc:  # no proof of a round: count it in the other ledger
        logger.warning("round ledger unread after a failed result write: %s", exc)
        return calibration_record
    landed = any((b.key, b.recorded_at, b.calibration) == (line.key, line.recorded_at, line.calibration) for b in booked)
    return None if landed else calibration_record


def _recovered_verdict(
    stdout: str, request_payload: Dict[str, Any], final_answer_dir: Optional[Path], verdict: _Verdict,
    calibration: Optional[calibration_answer.Booking],
) -> Tuple[Optional[final_answer_verdict.FinalAnswerVerdict], _Verdict]:
    """R6 (OI-2039): the final answer's verdict when the output has none; then the ADR-102 booking applied."""
    recovery = None
    if final_answer_dir is not None and not extract_verdict_block(stdout):
        recovery = _recover_from_final_answer(stdout, request_payload, final_answer_dir)
        verdict = _verdict_from_block(recovery.verdict) if recovery.recovered else verdict
    findings, residual_risk, parsed, raw_verdict = verdict
    findings, raw_verdict = gate_calibration.apply_booking(calibration, findings, raw_verdict)
    return recovery, (findings, residual_risk, parsed, raw_verdict)


def _refuse_or_book_run(
    *, gate: str, pr_number: Optional[int], pr_id: str, stdout: str,
    request_payload: Dict[str, Any], duration_seconds: float,
    requests_dir: Path, results_dir: Path, reports_dir: Path,
    _fail: Dict[str, Any], report_file: Path, findings: List[Dict[str, Any]],
    blocking: List[Dict[str, Any]], advisory: List[Dict[str, Any]],
    residual_risk: str, raw_verdict: Any, canonical_verdict: str,
    recovery: Optional[final_answer_verdict.FinalAnswerVerdict],
    reclassified: bool = False, calibration_record: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """The tail of :func:`materialize_artifacts` once its report is on disk and valid.

    Refuses a degenerate run and a run that wrote no verdict, else books it
    through :func:`_book_completed_run`.
    """
    # OI-1485: what the run DID, beside what it concluded. Measured from the
    # same stream the report already embeds, so this adds no new capture path
    # — the numbers were on disk all along and simply never reached the record
    # anyone merges on.
    # OI-1851: plus the diff coverage the prompt builder stamped on the payload.
    depth = gate_depth.with_diff_coverage(
        gate_depth.measure_execution_depth(stdout),
        request_payload.get("diff_coverage"),
    )

    # A run that reached a verdict without a single investigative action is an
    # absence of evidence, not a clean review. It books `unavailable` and lands
    # in required_reruns so it is bought again, rather than passing every
    # invariant and being read as a PASS. The report stays on disk: it is the
    # evidence of what the refused run said, and deleting it would repeat the
    # evidence loss the overwrite guard exists to prevent.
    if gate_depth.is_degenerate(depth):
        logger.warning(
            "gate_artifacts: REFUSING a degenerate %s run pr=%s — %s",
            gate, pr_id or pr_number, gate_depth.degenerate_detail(depth),
        )
        return _record_refused_run(
            gate, pr_number, pr_id, stdout, duration_seconds, request_payload,
            requests_dir, results_dir,
            "gate_execution_degenerate", gate_depth.degenerate_detail(depth), calibration_record=calibration_record,
            extra={
                "execution_depth": depth.to_dict(),
                "degenerate_report_path": str(report_file),
            },
        )

    # OI-1767: a run can clear every check above — real report file,
    # 3+ substantive lines, at least one investigative action where that is
    # measured — and still never have reached a verdict. Live evidence
    # (glm_gate, PR #1862, 2026-09-17): a run that wrote "De bevindingen zijn
    # geen blokkerende problemen. Het oordeel is geslaagd. Laat me het
    # neerschrijven." and stopped there — 5808 characters, 0 fenced blocks,
    # 0 mentions of "verdict" — booked `completed` because nothing upstream
    # of this point looks at whether the model actually WROTE its decision.
    #
    # OI-1770: the same holds for codex_gate. It was left out while
    # extract_verdict_block demanded a markdown fence, because codex writes its
    # verdict bare and the guard would then have booked a GOOD review as
    # `unavailable`. The reader now reads bare (with a line anchor against
    # echoed diffs, OI-1782), so that precondition holds. Measured on the 308
    # codex_gate reports under unified_reports/headless/: the reader finds a
    # verdict in 307. The one it does not (pr-861, 2026-06-14) is a run whose
    # stream ends on a command_execution result, with no verdict in either of
    # its two agent_messages. That is exactly the run this guard exists to refuse.
    #
    # Coverage is decided by :func:`_verdict_is_required`, on the provider
    # registry (harness lane, or a path binary whose stream the reader
    # unwraps). That is a structural check, not a gate-name branch (a
    # name-branch here would repeat OI-1763's defect). The contract these
    # gates run under (VERDICT_CONTRACT in gate_lane_contract.py,
    # _REVIEWER_VERDICT_TEMPLATE in gate_runner.py) asks for a JSON object
    # with a "verdict" key, and :func:`extract_verdict_block` checks for that
    # shape, fenced or bare.
    #
    # gemini_review, claude_github_optional, ci_gate and wiring_gate are NOT
    # covered; _verdict_is_required says why for each. For gemini_review the
    # cause is that its output is not one this reader can unwrap, so widening
    # onto it means teaching the reader first.
    #
    # R6 (OI-2039): a verdict recovered from the run's final answer counts as
    # written; the report on disk already carries it (see above).
    recovered = recovery is not None and recovery.recovered
    if _verdict_is_required(gate) and not extract_verdict_block(stdout) and not recovered:
        return _refuse_without_verdict(
            gate, pr_number, pr_id, stdout, duration_seconds, request_payload,
            requests_dir, results_dir, recovery, calibration_record,
        )
    return _book_completed_run(
        gate=gate, pr_number=pr_number, pr_id=pr_id,
        request_payload=request_payload, duration_seconds=duration_seconds,
        requests_dir=requests_dir, results_dir=results_dir, reports_dir=reports_dir,
        _fail=_fail, report_file=report_file, findings=findings, blocking=blocking,
        advisory=advisory, residual_risk=residual_risk, raw_verdict=raw_verdict,
        canonical_verdict=canonical_verdict, recovery=recovery, depth=depth,
        reclassified=reclassified, calibration_record=calibration_record,
    )


def _finish_summary(
    result_payload: Dict[str, Any], gate: str, raw_verdict: Any, reclassified: bool,
    depth: gate_depth.ExecutionDepth,
) -> None:
    """Reclassify when asked, then put the reviewer's test runs behind the summary (OI-3542)."""
    if reclassified:
        _reclassify_payload(result_payload, gate, raw_verdict)
    if tests := gate_depth.reviewer_tests(depth)[0]:
        result_payload["summary"] += f"; {tests}"


def _book_completed_run(
    *, gate: str, pr_number: Optional[int], pr_id: str,
    request_payload: Dict[str, Any], duration_seconds: float,
    requests_dir: Path, results_dir: Path, reports_dir: Path,
    _fail: Dict[str, Any], report_file: Path, findings: List[Dict[str, Any]],
    blocking: List[Dict[str, Any]], advisory: List[Dict[str, Any]],
    residual_risk: str, raw_verdict: Any, canonical_verdict: str,
    recovery: Optional[final_answer_verdict.FinalAnswerVerdict],
    depth: gate_depth.ExecutionDepth,
    reclassified: bool = False, calibration_record: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build the result payload of a run that cleared every refusal, write it and its sidecar.

    ``reclassified`` (ADR-080 besluit 1): the run said fail or blocked with zero
    findings. It is booked ``unavailable``/``verdict_without_findings`` with its
    own ``review_gate_result`` receipt, and no register event: it is no verdict.
    """
    contract_hash = _compute_contract_hash(request_payload, gate)
    now = utc_now_iso()

    # OI-1748: this function books `completed` unconditionally once it gets
    # this far (past the OI-1767 verdict-block guard above) — it has no way
    # to tell a harness-lane spawn failure "the caller handed me an error
    # report as stdout" from a real run on its own. That check on purpose
    # does NOT live here: a harness-lane spawn failure (quota/auth refusal,
    # proxy outage) is caught upstream, in
    # ``gate_runner._run_harness_lane_path``, by reading the failure_reason
    # its dispatcher's report carries in real YAML frontmatter — a guarantee
    # ONLY that caller has. The subprocess strategy that also
    # call this function hand it raw model stdout, never a governed report,
    # so parsing frontmatter out of it here would be a second, weaker check
    # guessing at a shape those callers never promise. One slot, at the
    # caller that actually has the signal, beats two half-checks.
    real_dispatch_id = request_payload.get("dispatch_id", "")
    # OI-1851: a clean run on a cut diff it did not read the rest of reviewed
    # PART of the PR (#1915). A rejection of the part it saw still stands.
    coverage_gap = gate_depth.coverage_gap(depth)
    partial = bool(coverage_gap) and not blocking and not reclassified
    if partial:
        logger.warning(
            "gate_artifacts: %s run pr=%s covers part of the diff only — %s",
            gate, pr_id or pr_number, coverage_gap,
        )
    result_payload: Dict[str, Any] = {
        "gate": gate,
        "pr_id": pr_id or (str(pr_number) if pr_number else ""),
        "pr_number": pr_number,
        "status": "partial_review" if partial else "completed",
        "summary": (
            f"{gate} PARTIAL_REVIEW ({coverage_gap}) — NOT a pass" if partial
            else f"{gate} execution completed successfully"
        ),
        "contract_hash": contract_hash,
        "report_path": str(report_file),
        "findings": findings,
        "blocking_findings": blocking,
        **advisory_record_fields(advisory),
        "required_reruns": [],
        "residual_risk": residual_risk,
        "duration_seconds": duration_seconds,
        "execution_depth": depth.to_dict(),
        "recorded_at": now,
    }
    if partial:
        result_payload["reason"] = "diff_truncated"
        result_payload["reason_detail"] = coverage_gap
    # OI-1443: pin the prompt this run actually sent. Two glm_gate runs on the
    # same commit differed by 227 input tokens (26829 against 27056) and there
    # was no way to ask what was different about them, because the record names
    # the commit and the contract but not the thing the model was handed. The
    # contract_hash covers the review CONTRACT; it does not cover the assembled
    # prompt, which is where injected context and skill bodies land.
    #
    # results_dir is <data_dir>/state/review_gates/results, so the data dir is
    # three levels up. Derived from the explicit parameter rather than from an
    # ambient resolver so a test or a migration can point this anywhere.
    if real_dispatch_id:
        prompt_sha = final_prompt_sha_for_dispatch(
            real_dispatch_id, results_dir.parents[2],
        )
        if prompt_sha:
            result_payload["final_prompt_sha256"] = prompt_sha
    gate_recorder.stamp_request_identity(result_payload, request_payload)
    if real_dispatch_id:
        result_payload["dispatch_id"] = real_dispatch_id
    _stamp_run_settings(result_payload, request_payload, gate)
    _stamp_verdict_source(result_payload, raw_verdict, recovery)
    _finish_summary(result_payload, gate, raw_verdict, reclassified, depth)
    result_payload.update(_calibration_of_result(calibration_record, result_payload, request_payload, results_dir))

    request = GateRequest(requests_dir, request_payload, {"completed_at": now})
    if (write_err := _write_result_record(
        results_dir, gate, pr_number, pr_id, result_payload, report_file, request, reclassified=reclassified,
    )):
        return _record_uncounted(
            _unless_round_landed(calibration_record, result_payload, results_dir), **_fail, reason="artifact_materialization_failed", reason_detail=write_err,
        )

    _write_pipeline_sidecar(reports_dir, result_payload, real_dispatch_id, gate, pr_number, pr_id)
    if not reclassified:
        _emit_register_event(gate, canonical_verdict, blocking, real_dispatch_id, pr_number, pr_id)
    return result_payload


def _record_refused_run(
    gate: str, pr_number: Optional[int], pr_id: str, stdout: str,
    duration_seconds: float, request_payload: Dict[str, Any],
    requests_dir: Path, results_dir: Path, reason: str, reason_detail: str,
    calibration_record: Optional[Dict[str, Any]] = None, **extra_kw: Any,
) -> Dict[str, Any]:
    """Book a run refused by the identity guard (OI-1725) or as degenerate (OI-1485).

    ``extra_kw`` carries ``extra=`` for the degenerate refusal only, so the
    identity refusal without a re-ask calls ``record_failure`` without it, as it always did.
    """
    if counted := _count_uncounted(
        calibration_record, reason, gate=gate, pr_number=pr_number, pr_id=pr_id,
        request_payload=request_payload, results_dir=results_dir,
    ):
        extra_kw["extra"] = {**extra_kw.get("extra", {}), **counted}
    return gate_recorder.record_failure(
        gate=gate, pr_number=pr_number, pr_id=pr_id,
        result={
            "reason": reason,
            "reason_detail": reason_detail,
            "duration_seconds": duration_seconds,
            "partial_output_lines": len(stdout.splitlines()),
            "runner_pid": os.getpid(),
        },
        request_payload=request_payload,
        requests_dir=requests_dir,
        results_dir=results_dir,
        **extra_kw,
    )


# ---------------------------------------------------------------------------
# Consistency verification (GATE-12/13)
# ---------------------------------------------------------------------------


def verify_artifact_consistency(
    result_path: Path,
    contract_content: str = "",
) -> bool:
    """Verify artifact consistency (GATE-12/13). Returns True if all checks pass."""
    if not result_path.exists():
        return False
    try:
        result = json.loads(result_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return False

    report_path = result.get("report_path", "")
    if report_path:
        rp = Path(report_path)
        if not rp.exists() or rp.stat().st_size == 0:
            return False

    if contract_content and result.get("contract_hash"):
        expected = hashlib.sha256(contract_content.encode("utf-8")).hexdigest()[:16]
        if result["contract_hash"] != expected:
            return False

    for field in ("gate", "status", "recorded_at"):
        if field not in result:
            return False
    return True

