#!/usr/bin/env python3
"""Admission of a harness review seat on its sandbox proof (bouwer-sandbox P5a, plan-harness §6).

``admit`` reads the proof only through ``harness_sandbox_proof.read_status``. At every check, in both
modes, it writes ``health/harness_seat_proof.json`` and keeps one inbox item per
``(condition, claude_cli_version, boundary_digest)``. ``observe`` (the default) never refuses; the
caller refuses only on ``Admission.mode == "enforce"``.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple, Optional

import harness_sandbox_proof as proof
import operator_queue
from atomic_io import atomic_write_json
from gate_lane_rows import GATE_LANE_ROWS

log = logging.getLogger(__name__)

ADMISSION_KEY = "VNX_HARNESS_SEAT_ADMISSION"
OBSERVE, ENFORCE = "observe", "enforce"
SEAT_FAMILIES = ("deepseek", "glm")  # the harness seats this admission judges (read from the lane rows)
GLM_REFUSED = "glm_refused"
HEALTH_FILE = Path("health") / "harness_seat_proof.json"
HEALTH_MAX_AGE = timedelta(hours=24)
OPENED_BY = "harness_seat_admission"
REF_PREFIX = f"config:{ADMISSION_KEY}:"
NEXT_ACTION = "Run the P4 sandbox probe through operating; until then the seat has no valid proof."


def _family(gate: str) -> str:
    return next((row.family for row in GATE_LANE_ROWS if row.gate == gate), "")


class Admission(NamedTuple):
    admitted: bool
    condition: str  # "valid" admits; "not_applicable" for a gate without a sandbox seat
    detail: str
    mode: str = OBSERVE

    @property
    def refusal(self) -> str:
        return f"lane_unsandboxed:{self.condition}"


def read_mode(state_dir: Path, project_id: str) -> str:
    """``enforce`` only when the key says exactly so; unset, unknown or unreadable is ``observe``."""
    import config_registry

    try:
        raw = (config_registry.get_for_project(ADMISSION_KEY, project_id, state_dir) if project_id
               else config_registry.get(ADMISSION_KEY))
    except (ValueError, OSError) as exc:
        log.warning("%s unreadable (%s); using %s", ADMISSION_KEY, exc, OBSERVE)
        return OBSERVE
    value = (raw or "").strip()
    if value in (OBSERVE, ENFORCE):
        return value
    if value:
        log.warning("%s=%r is not %s or %s; using %s", ADMISSION_KEY, value, OBSERVE, ENFORCE, OBSERVE)
    return OBSERVE


def _status(state_dir: Path, project_id: str) -> tuple[proof.Status, Optional[dict]]:
    """The proof status; a failed read of the current values replaces a ``*_changed`` result."""
    failure: Optional[proof.Status] = None
    current: Optional[dict] = None
    try:
        current = proof.current_values()
    except proof.ProofRefused as exc:
        failure = proof.Status(str(exc).split(":")[0], str(exc))
    except Exception as exc:  # vnx-silent-except: booked as proof_unknown, which the health file and inbox show
        failure = proof.Status("proof_unknown", f"current values unreadable: {type(exc).__name__}: {exc}")
    status = proof.read_status(state_dir, project_id, current if failure is None else {})
    if failure is not None and status.condition in proof.CHANGED.values():
        status = failure
    return status, current


def _write_health(state_dir: Path, mode: str, status: proof.Status, current: Optional[dict]) -> None:
    path = Path(state_dir) / HEALTH_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(path, {
        "written_at": datetime.now(timezone.utc).isoformat(), "mode": mode, "condition": status.condition,
        "recorded": status.detail, "current": current, "next_action": NEXT_ACTION})


def read_health(state_dir: Path, *, now: Optional[datetime] = None) -> dict:
    """``{"freshness": "current"|"stale", "reason", "health"}``; anything unreadable or old is ``stale``."""
    path = Path(state_dir) / HEALTH_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        written = operator_queue.parse_ts(data["written_at"])
        condition = data.get("condition")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return {"freshness": "stale", "reason": f"unreadable: {type(exc).__name__}", "health": None}
    now = now or datetime.now(timezone.utc)
    if written is None:
        reason = "written_at is missing, unparsable or has no timezone"
    elif written > now:
        reason = "written_at is in the future"
    elif now - written > HEALTH_MAX_AGE:
        reason = "older than 24 hours"
    elif not isinstance(condition, str) or not condition:
        reason = "condition is missing"
    else:
        return {"freshness": "current", "reason": None, "health": data}
    return {"freshness": "stale", "reason": reason, "health": data}


def _sync_inbox(state_dir: Path, project_id: str, gate: str, status: proof.Status, current: Optional[dict]) -> None:
    """One open item per (condition, cli version, boundary digest); closed only by a valid current record."""
    values = current or {}
    cli, digest = values.get("claude_cli_version", "unknown"), str(values.get("boundary_digest", "unknown"))[:12]
    ref = f"{REF_PREFIX}{status.condition}:{cli}:{digest}"
    state = operator_queue.read_state(project_id, state_dir=state_dir)
    if state["status"] != "ok":
        raise operator_queue.QueueUnreadable(state["reason"], state["line"])
    mine = [p for p in state["points"].values() if str(p["ref"]).startswith(REF_PREFIX)]
    if status.condition == "valid":
        if _family(gate) == "deepseek":
            evidence = "valid proof for " + json.dumps(current)
            glm_prefix = f"{REF_PREFIX}{GLM_REFUSED}:"  # GLM stays unsandboxed: its item is not a deepseek proof condition
            for point in (p for p in mine if p["state"] == "open" and not str(p["ref"]).startswith(glm_prefix)):
                operator_queue.close_point(project_id, point["point_id"], uitkomst="beantwoord",
                                           bewijs=evidence, beantwoord_door=OPENED_BY, state_dir=state_dir)
        return
    same = [p for p in mine if p["ref"] == ref]
    if any(p["state"] == "open" for p in same):
        return
    operator_queue.open_point(
        project_id, bron=8, ref=ref, revisie=max((p["revisie"] for p in same), default=0) + 1,
        vraag=(f"De reviewstoel van {gate.removesuffix('_gate')} draait zonder geldig sandboxbewijs "
               f"({status.condition}). Draai P4 via operating.")[:200],
        sluit_bij="Een geldig sandboxbewijs voor de huidige CLI-versie en sandboxgrens staat in sandbox_proof.ndjson.",
        opened_by=OPENED_BY, state_dir=state_dir)


def admit(state_dir: Path, project_id: str, gate: str) -> Admission:
    """Admission of ``gate``'s seat; writes the health file and the inbox signal, never refuses by itself."""
    if _family(gate) not in SEAT_FAMILIES:
        return Admission(True, "not_applicable", f"{gate} has no sandbox seat")
    mode = read_mode(state_dir, project_id)
    status, current = _status(state_dir, project_id)
    if _family(gate) == "glm":
        status = proof.Status(GLM_REFUSED, "glm has no sandboxed seat")
    try:
        _write_health(state_dir, mode, status, current)
    except OSError as exc:
        log.warning("harness seat health file not written: %s", exc)
    if project_id:
        try:
            _sync_inbox(state_dir, project_id, gate, status, current)
        except (operator_queue.QueueRefused, operator_queue.QueueUnreadable, OSError) as exc:
            log.warning("harness seat inbox signal not written: %s", exc)
    else:
        log.warning("harness seat inbox signal skipped: the state dir names no project")
    return Admission(status.condition == "valid", status.condition, status.detail, mode)
