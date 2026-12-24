"""Plan-gate-pass evidence — the durable, tamper-evident record that a track's
plan-first gate passed, plus its reader (used for promotion and signing, ADR-056).

When a track's ``OI-PLAN`` plan-first gate is resolved (``plan-gate run`` PASS or
``plan-gate attest``), emit a hash-chained ``plan_gate_pass`` record keyed by
``track_id`` into ``.vnx-attest/plan-gates.ndjson``. Unlike the evidence-bound
gate's diff-bound receipts, a plan-gate pass PREDATES the diff, so the record is
TRACK-keyed, not content-keyed — the correct front link of the requirements-
traceability chain (PRD → track → plan-gate-pass → dispatch → receipt → PR).

Two callers read the record through ``verify_plan_gate_pass``:
``plan_gate_enforcement.verify_promotion_grant`` (``vnx deliverable promote``: a T0 is
refused without the grant its ``VNX_T0_PROMOTION_MANDATE`` asks for; actor class
``operator`` promotes without the record being read) and
``planning_cli.cmd_plan_gate_sign`` (``plan-gate sign``: exit 3 without a record). No
merge is refused on it: ``verify_pr`` and ``pr_merge`` do not read it. The dispatch door
reads the ``OI-PLAN`` blocker in the store, not this record.

Reuses the D1 attestation primitives (``sign_manifest`` / ``verify_attestation``) and the
hash chain. ``plan-gate run`` and ``attest`` write unsigned, hash-chained records; only
``plan-gate sign`` appends a signed copy of the latest one. Emission is best-effort
and never raises — it must not break the plan-gate resolution it hangs off.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional, Tuple

_LEDGER = ".vnx-attest/plan-gates.ndjson"
RECORD_TYPE = "plan_gate_pass"

# verification states
VERIFIED = "verified"          # a signed record exists AND its signature verifies
PRESENT_UNSIGNED = "present"   # a hash-chained record exists but is unsigned/unverifiable
ABSENT = "absent"              # no plan-gate-pass record for this track
_RESERVED_FIELDS = ("type", "prev_hash", "signature", "signer_identity")  # skipped from extra_fields
_IDENTITY_FIELDS = ("track_id", "project_id")  # an extra_fields value other than the argument refuses the append


def _ledger_path(repo_root: "str | Path") -> Path:
    return Path(repo_root) / _LEDGER


class LatestPassChanged(Exception):
    """The pass a caller signed is no longer the latest of its track: nothing was appended (OI-2849)."""


_TRACE_PROFILE_PREFIX = "profile="


def profile_label_from_trace(gov_trace: str) -> str:
    """The ``<profile> (<source>)`` label ``planning_cli._panel_gov_trace`` put in ``gov_trace``, else ``""``.

    The gate profile (``VNX_GOVERNANCE_PROFILE``) and its source sit next to the seats on the
    evidence record in the same words as in the trace (gate-profiel P6). A trace without the
    part (a project whose profile key is not set) gives ``""`` and the record carries no
    ``gate_profile``: unknown, never ``standard``. Parts are separated by ``"; "``.
    """
    for part in str(gov_trace or "").split("; "):
        if part.startswith(_TRACE_PROFILE_PREFIX):
            return part[len(_TRACE_PROFILE_PREFIX):].strip()
    return ""


def emit_plan_gate_pass(
    *,
    repo_root: "str | Path",
    track_id: str,
    project_id: str,
    resolver: str,                 # "run" | "attest"
    timestamp: str,
    approval_id: Optional[str] = None,
    reason: Optional[str] = None,
    signer_identity: Optional[str] = None,
    key_path: "str | Path | None" = None,
    seats: Optional[int] = None,
    scope: Optional[str] = None,
    governance_variant: Optional[str] = None,
    gov_trace: Optional[str] = None,
    extra_fields: Optional[Dict[str, Any]] = None,
    verify_with: "str | Path | None" = None,
    expect_latest_hash: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Append a ``plan_gate_pass`` record for a track to the repo-committed ledger.

    ``seats`` carries how many panel seats decided a ``run``-resolver pass and
    ``scope`` whether it was a light or heavy run — a light pass is a REAL pass,
    so its record must state the reduced panel size that certified it.

    ``governance_variant`` and ``gov_trace`` (since 2026-08-15) carry the
    governance decision that sized the pass under its own names: the variant is
    the OUTCOME (which seat-ladder step fired) and the trace is the REASON (the
    derivation: weight, new-feature flag, seat count, chosen-by, override
    direction). They are written only when provided (not ``None``), because a
    manual ``attest`` resolver performs no derivation and must not carry a
    fabricated one. On the round record (``record_round``) the same pair is
    always present with an empty-string default — there an empty value means
    "no derivation for this round"; here absence means "no derivation at all".
    Signed when ``key_path`` + ``signer_identity`` are provided (tamper-proof);
    otherwise appended unsigned but hash-chained (tamper-evident). ``extra_fields`` are copied
    on before signing (``track_id``/``project_id`` only with the argument's own value, else ``None``); a signed record failing ``verify_with`` is not appended (OI-2849), and with
    ``expect_latest_hash`` a latest pass of another hash, rechecked under the append's ledger lock,
    raises ``LatestPassChanged`` unwritten. Otherwise best-effort: the record, or ``None`` on failure.
    """
    try:
        from ndjson_hash_chain import _append_chained_entry_locked, _ledger_locked, compute_entry_hash  # noqa: PLC0415

        record: Dict[str, Any] = {
            "type": RECORD_TYPE,
            "track_id": track_id,
            "project_id": project_id,
            "resolver": resolver,
            "resolved_at": timestamp,
        }
        if seats is not None:
            record["seats"] = seats
        if scope:
            record["scope"] = scope
        if approval_id:
            record["approval_id"] = approval_id
        if reason:
            record["reason"] = reason
        if governance_variant is not None:
            record["governance_variant"] = governance_variant
        if gov_trace is not None:
            record["gov_trace"] = gov_trace
            label = profile_label_from_trace(gov_trace)
            if label:
                record["gate_profile"] = label
        for key, value in (extra_fields or {}).items():
            if key in _IDENTITY_FIELDS and value != record[key]:
                return None  # the recheck and the append must target the same track and project
            if key not in _RESERVED_FIELDS:
                record[key] = value
        if key_path and signer_identity:
            from attestation import sign_manifest, verify_attestation  # lazy: ssh-keygen path only
            record["signer_identity"] = signer_identity
            record = sign_manifest(record, key_path)
            if verify_with is not None and not verify_attestation(record, verify_with):
                return None

        ledger = _ledger_path(repo_root)
        ledger.parent.mkdir(parents=True, exist_ok=True)
        with _ledger_locked(ledger):  # one hold for the recheck and the append (ADR-034 § 4)
            latest = verify_plan_gate_pass(repo_root, track_id, project_id)[1] if expect_latest_hash else None
            if expect_latest_hash and (latest is None or compute_entry_hash(latest) != expect_latest_hash):
                raise LatestPassChanged(track_id)
            _append_chained_entry_locked(ledger, record)
        return record
    except LatestPassChanged:
        raise
    except Exception:  # noqa: BLE001 — emission must never break the gate resolution
        return None


def verify_plan_gate_pass(
    repo_root: "str | Path",
    track_id: str,
    project_id: str,
    allowed_signers: "str | Path | None" = None,
) -> Tuple[str, Optional[Dict[str, Any]]]:
    """Return ``(state, record)`` for a track's plan-gate pass.

    Walks the hash-chained ledger for the LATEST ``plan_gate_pass`` matching
    ``(track_id, project_id)``. If ``allowed_signers`` is given and the record's
    signature verifies → ``VERIFIED``; a present-but-unverifiable record →
    ``PRESENT_UNSIGNED``; nothing → ``ABSENT``. Read-only; never raises.
    """
    ledger = _ledger_path(repo_root)
    if not ledger.exists():
        return (ABSENT, None)

    latest: Optional[Dict[str, Any]] = None
    try:
        from ndjson_hash_chain import walk_chain  # noqa: PLC0415
        for _i, entry, _h in walk_chain(ledger):
            if not isinstance(entry, dict):
                continue
            if entry.get("type") != RECORD_TYPE:
                continue
            if entry.get("track_id") != track_id:
                continue
            if entry.get("project_id") not in (None, project_id):
                continue
            latest = entry  # last match wins — the most recent pass
    except Exception:  # noqa: BLE001
        return (ABSENT, None)

    if latest is None:
        return (ABSENT, None)

    if allowed_signers is not None:
        try:
            from attestation import verify_attestation  # noqa: PLC0415
            manifest = {k: v for k, v in latest.items() if k != "prev_hash"}
            if verify_attestation(manifest, allowed_signers):
                return (VERIFIED, latest)
        except Exception:  # vnx-silent-except: signature verify is best-effort; fall through to PRESENT
            pass
    return (PRESENT_UNSIGNED, latest)
