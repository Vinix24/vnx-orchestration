"""plan_gate_tiebreaker.py — plan-gate round records, and what the review-cap tiebreaker shares.

The plan-gate tiebreaker this module is named after is gone (operator decision
2026-12-12, B-20261212-b0205cce; ADR-030). It holds now:

  1. The plan gate's round records: one ``plan_gate_round`` per seat round in the
     seat ledger (``.vnx-attest/plan-gate-seats.ndjson``), with the sha256 of the
     plan and each seat's verdict; what a round means for the gate
     (``round_result``); and which plan version needs a seat round
     (``route_plan_gate``). Old ``tiebreak:START``/``tiebreak:STOP`` round records
     stay in the ledger and are skipped as no seat round.
  2. What ``review_cap_tiebreaker`` (ADR-041) uses: the config path, the model
     resolved from the registry (ADR-036), the cost line of one call, the lane
     status of a call without an answer, the fence disarming and the two error
     classes. ``review_cap_aftermath`` uses ``_open_items_store_override``.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import plan_gate_panel as pgp  # noqa: PLC0415  (sibling module, on sys.path)

logger = logging.getLogger(__name__)

# The round-counter record type, appended to the SAME seat ledger as the
# per-seat verdicts (SEAT_LEDGER_RELPATH). One ``plan_gate_round`` record per
# round per track; the round number is the highest ``round`` read back, and the
# plan versions are the seat rounds grouped by ``plan_sha256``. This is the
# "existing plan-gate state" the dispatch names — no second store.
ROUND_RECORD_TYPE = "plan_gate_round"

# The per-round count of seats that actually produced a readable verdict
# (OI-1280). Written on every round record from 2026-09-06 on; ABSENT on every
# record written before that. The absence is meaningful and is treated as
# "unknown", never as zero-with-confidence — see PlanVersion.
SCORED_SEATS_KEY = "scored_seats"

# The answer fence of the removed plan-gate tiebreaker. Old reports still carry it,
# so ``_disarm_fences`` keeps breaking it in text a brief embeds.
TIEBREAKER_FENCE = "vnx-plan-tiebreak"

# The ``outcome`` a seat round's record carries. A tiebreaker round carries
# ``tiebreak:START`` / ``tiebreak:STOP`` and is never a plan version's seat round.
SEAT_ROUND_OUTCOME = "panel"

# What a run on a plan version does (``route_plan_gate``).
ROUTE_SEAT_ROUND = "seat_round"          # no BLOCK on this version: its seat reads it
ROUTE_PLAN_UNCHANGED = "plan_unchanged"  # this version got a BLOCK: change the plan

# What a seat round means for the gate (``round_result``). PASS and REVISE clear it.
PASS = "PASS"
REVISE = "REVISE"
BLOCK = "BLOCK"
INCOMPLETE = "INCOMPLETE"  # a required seat gave no readable verdict
INFRA_FAIL = "INFRA_FAIL"  # no seat gave a readable verdict


class TiebreakerParseError(ValueError):
    """The tiebreaker's answer did not satisfy the strict contract.

    Raised LOUD (never silently filled-in) when the model returned:
      - no parseable fence, or a fence that is not valid JSON / not an object;
      - an ``outcome`` the rule does not allow;
      - a ``findings``/``blocking_findings`` list (a seat returns findings; the
        tiebreaker returns a decision — a list means the model answered as a
        panel seat, not a tiebreaker);
      - more than one intervention (the brief allows at most one).

    The raw text is attached as ``raw`` so a caller can surface what failed to
    parse, not just that it failed.
    """

    def __init__(self, message: str, *, raw: str = "") -> None:
        super().__init__(message)
        self.raw = raw


class TiebreakerNoAnswerError(Exception):
    """The lane produced no model answer; governance synthesized the report.

    Distinct from ``TiebreakerParseError``: a parse failure means the model DID
    answer but the answer failed the strict contract. This means there was no
    answer to parse at all — the lane timed out / errored / never authored a
    report, so the governance layer fabricated the body (which carries
    ``SYNTHESIZED_REPORT_MARKER``). Carries the lane ``status`` so the caller
    names the actual state instead of blaming the parser:

      - ``timeout``    — a synthesized report whose Status line names a timeout,
        a hung lane subprocess (``subprocess.TimeoutExpired``), or a report
        whose frontmatter says the lane's own deadline stopped it (OI-2066);
      - ``error``      — a synthesized report whose Status line names an error;
      - ``empty``      — an empty completion (zero tokens / whitespace-only);
      - ``no-output``  — the lane dropped without authoring a report file (the
        dispatcher raised instead of returning text);
      - ``unknown``    — a synthesized report with no readable Status line.

    Both keep the track blocked; only the reported reason differs.
    """

    def __init__(self, status: str = "unknown", *, raw: str = "") -> None:
        super().__init__(
            f"tiebreaker lane delivered no answer (status={status}); "
            "governance synthesized the report"
        )
        self.status = status
        self.raw = raw


# The synthesized body carries the lane status on a ``- Status: <status>`` line
# (see dispatch_govern._synthesize). Extracted so the no-answer reason names the
# actual state (timeout / error) rather than a bare "no answer".
_SYNTH_STATUS_RE = re.compile(r"^\s*-\s*Status:\s*(.+?)\s*$", re.MULTILINE)


def _extract_synthesized_status(report_text: str) -> str:
    """The lane status from a synthesized report's ``- Status:`` line, else "unknown"."""
    match = _SYNTH_STATUS_RE.search(report_text or "")
    if match:
        return match.group(1).strip() or "unknown"
    return "unknown"


def _raised_lane_status(exc: BaseException) -> str:
    """The no-answer status for a dispatcher that RAISED instead of returning a report.

    The real dispatcher (``_make_default_dispatcher``) raises when the lane never
    delivered a report: a hung lane subprocess surfaces as
    ``subprocess.TimeoutExpired`` (a timeout); anything else (e.g. ``RuntimeError``
    "no report for ..." when ``_read_report`` found no report file) means the lane
    dropped without authoring a report at all. Both are the "proces dat wegvalt
    zonder uitvoer" no-answer form — the reason names the lane state, never the
    parser and never a decision.
    """
    import subprocess  # noqa: PLC0415

    if isinstance(exc, subprocess.TimeoutExpired):
        return "timeout"
    return "no-output"


# ---------------------------------------------------------------------------
# Config loading
# ---------------------------------------------------------------------------

def _tiebreaker_config_path() -> Path:
    """The on-disk config resolved the same way as the seat list
    (``configs/plan_gate_panel.yaml`` at the repo root / central install root)."""
    return pgp._default_panel_config_path()


# ---------------------------------------------------------------------------
# Registry-sourced model identity (ADR-036)
# ---------------------------------------------------------------------------

def resolve_tiebreaker_model(
    config: Dict[str, Any],
    *,
    registry_path: Optional[Path] = None,
) -> Tuple[str, str, str]:
    """Resolve the tiebreaker's (provider, model_key, dispatch_model_arg).

    Model identity comes from the registry (``wave7_models.yaml``), never a
    Python literal on the dispatch path (ADR-036). The provider+model pair from
    the config is validated against the registry: the provider section must
    exist, be enabled, and carry a ``dispatch_enum``; the model key must exist
    under it. An unknown provider or model raises ``RegistryLookupError`` naming
    what was missing and where it was looked for — the same fail-loud contract
    the static router uses (``provider_registry._resolve_step``). Never a silent
    None.

    Returns ``(provider, model_key, cli_model_arg)``:
      - ``provider`` is the DISPATCH enum the lane consumes
        (``pcfg.dispatch_enum``) — e.g. ``claude`` for the ``anthropic``
        section, ``deepseek-harness`` for the ``deepseek_harness`` section. This
        is what ``_make_default_dispatcher`` keys its lane split on; it is NOT
        the registry section key (that is the config INPUT).
      - ``model_key`` is the registry model key (e.g. ``fable-5``).
      - ``cli_model_arg`` is the ``cli_model_arg`` the registry carries for that
        model (the string handed to the dispatch lane), falling back to the
        model key when the registry entry carries no ``cli_model_arg`` (the
        anthropic section's models do not, so the model key IS the cli arg).
    """
    from providers.provider_registry import (  # noqa: PLC0415
        RegistryLookupError,
        load,
    )

    provider_key = config["provider"]
    model_key = config["model"]

    registry = load(registry_path)
    pcfg = registry.get(provider_key)
    if pcfg is None:
        raise RegistryLookupError(
            f"tiebreaker provider {provider_key!r} is not in the registry "
            f"(checked wave7_models.yaml) — add it or fix "
            f"configs/plan_gate_panel.yaml review_cap_tiebreaker.provider"
        )
    if not pcfg.enabled:
        raise RegistryLookupError(
            f"tiebreaker provider {provider_key!r} is disabled in the registry"
        )
    if not pcfg.dispatch_enum:
        raise RegistryLookupError(
            f"tiebreaker provider {provider_key!r} has no dispatch_enum in the "
            "registry — add one (or pick a routable provider) so the tiebreaker "
            "knows which lane to dispatch through"
        )
    model = pcfg.models.get(model_key)
    if model is None:
        raise RegistryLookupError(
            f"tiebreaker model {model_key!r} is not under provider "
            f"{provider_key!r} in the registry — add it or fix "
            f"configs/plan_gate_panel.yaml review_cap_tiebreaker.model"
        )
    # The anthropic registry models carry no cli_model_arg (the model key is the
    # arg the claude/tmux lane takes, e.g. "fable-5"). Fall back to the model
    # key so a registry section without cli_model_arg still resolves.
    cli_arg = model.cli_model_arg or model_key
    # Route by the DISPATCH enum (claude / deepseek-harness / ...), not the
    # registry section key (anthropic / deepseek_harness / ...) — the lane split
    # in _make_default_dispatcher keys off the enum, not the section key.
    return pcfg.dispatch_enum, model_key, cli_arg


# ---------------------------------------------------------------------------
# Round counter (punt 7) — persisted in the seat ledger
# ---------------------------------------------------------------------------

def _round_ledger_path(seat_ledger_path: Optional[Path]) -> Optional[Path]:
    """The ledger the round counter lives in.

    The round counter shares the seat ledger (``SEAT_LEDGER_RELPATH``): a
    ``plan_gate_round`` record is appended per round, and the counter is the
    highest ``round`` read back from that same file. There is deliberately no
    second store — ``None`` when no seat ledger path is resolvable (a test that
    injects a dispatcher and passes no path skips persistence).
    """
    return seat_ledger_path


def _iter_round_records(
    seat_ledger_path: Optional[Path], track_id: str, project_id: str,
):
    """Yield the ``plan_gate_round`` records for ``(track_id, project_id)``.

    The one reader of the round ledger. ``read_round_count`` and
    ``plan_versions`` both go through it so they can never disagree on which
    records belong to a track. Read-only and non-raising: a corrupt line
    is skipped (mirroring ``walk_chain``'s tolerance, so a damaged tail never
    blocks the gate), an unreadable file yields nothing.
    """
    if seat_ledger_path is None or not seat_ledger_path.exists():
        return
    try:
        with seat_ledger_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(rec, dict):
                    continue
                if rec.get("type") != ROUND_RECORD_TYPE:
                    continue
                if rec.get("track_id") != track_id:
                    continue
                if rec.get("project_id") not in (None, project_id):
                    continue
                yield rec
    except OSError:
        return


def read_round_count(
    seat_ledger_path: Optional[Path], track_id: str, project_id: str,
) -> int:
    """The highest ``round`` number recorded for ``(track_id, project_id)``.

    Reads the seat ledger (the existing plan-gate state) and returns the max
    ``round`` across ``plan_gate_round`` records for this track. ``0`` when the
    ledger is absent or has no round records for the track yet — the gate has
    not run a round. Read-only; never raises (a corrupt ledger line is skipped,
    mirroring ``walk_chain``'s tolerance, so a damaged tail never blocks the
    gate). This is the value the dispatch's persistence test reads back: write,
    discard the writer, read again, believe the file — not the return value.

    This counts rounds that RAN and numbers the next one. Whether the plan was
    READ, and which plan, is ``plan_versions``' question (P2).
    """
    highest = 0
    for rec in _iter_round_records(seat_ledger_path, track_id, project_id):
        try:
            rnd = int(rec.get("round", 0))
        except (TypeError, ValueError):
            continue
        if rnd > highest:
            highest = rnd
    return highest


def plan_sha256(plan_text: str) -> str:
    """The sha256 of the plan text a seat reads: the identity of one plan version (P2)."""
    return hashlib.sha256(plan_text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class PlanVersion:
    """One seat round on one plan version, as ``plan_versions`` reads it back.

    ``key`` is the plan's sha256, or ``legacy:<n>`` for a record written before
    P2 (no hash): such a record is a plan version of its own. ``read`` is True
    when a seat produced a readable verdict in that round (``scored_seats >= 1``);
    a record MISSING ``scored_seats`` (written before 2026-09-06) is unknown, not
    read (OI-1280). ``seat_verdicts`` is what the seats said on it.
    """
    key: str
    plan_sha256: str
    read: bool
    seat_verdicts: List[Dict[str, Any]] = field(default_factory=list)


def _round_was_read(rec: Mapping[str, Any]) -> bool:
    if SCORED_SEATS_KEY not in rec:
        return False  # older-schema record: unknown, not zero — and not read
    try:
        return int(rec.get(SCORED_SEATS_KEY) or 0) >= 1
    except (TypeError, ValueError):
        return False


def plan_versions(
    seat_ledger_path: Optional[Path], track_id: str, project_id: str,
) -> List[PlanVersion]:
    """Every seat round of ``(track_id, project_id)``, in ledger order (P2).

    A tiebreaker round is skipped: it is no seat reading a plan. Read-only;
    never raises (``_iter_round_records``' tolerance).
    """
    versions: List[PlanVersion] = []
    for index, rec in enumerate(_iter_round_records(seat_ledger_path, track_id, project_id)):
        if rec.get("outcome") != SEAT_ROUND_OUTCOME:
            continue
        digest = str(rec.get("plan_sha256") or "")
        verdicts = rec.get("seat_verdicts")
        versions.append(PlanVersion(
            key=digest or f"legacy:{index}", plan_sha256=digest,
            read=_round_was_read(rec),
            seat_verdicts=list(verdicts) if isinstance(verdicts, list) else [],
        ))
    return versions


def round_result(
    decision: str, seat_verdicts: Sequence[Mapping[str, Any]], *, quorum: int,
) -> str:
    """What one seat round means for the gate: PASS, REVISE, BLOCK, INCOMPLETE or INFRA_FAIL (P9).

    ``decision`` is the panel rule's, ``seat_verdicts`` is ``seat_verdicts_of``'s
    list. The rule says REVISE for a BLOCK, for a silent seat and for a round below
    quorum too, so a REVISE counts only when a seat said it, no seat stayed silent
    and ``quorum`` seats were readable. A BLOCK from any seat holds. Anything else,
    an unknown value included, is INCOMPLETE and holds the gate.
    """
    said = [verdict.get("verdict") for verdict in seat_verdicts]
    if "block" in said:
        return BLOCK
    if decision in (PASS, INFRA_FAIL):
        return decision
    readable = sum(1 for word in said if word in ("pass", "revise"))
    if decision == REVISE and "revise" in said and "no-verdict" not in said and readable >= quorum:
        return REVISE
    return INCOMPLETE


@dataclass(frozen=True)
class PlanGateRoute:
    """What a run on one plan version does, and why (``route_plan_gate``)."""
    action: str                 # ROUTE_SEAT_ROUND | ROUTE_PLAN_UNCHANGED
    rationale: str


def route_plan_gate(versions: Sequence[PlanVersion], digest: str) -> PlanGateRoute:
    """Whether the plan ``digest`` gets a seat round (P9).

    Only a read round on this exact version in which a seat said BLOCK stops it: the
    same seat on the same plan says the same thing. Every other version is read,
    also one read with REVISE before P9 whose blocker is still open.
    """
    short = digest[:12]
    blocked = any(
        isinstance(verdict, Mapping) and verdict.get("verdict") == "block"
        for version in versions if version.read and version.key == digest
        for verdict in version.seat_verdicts
    )
    if blocked:
        return PlanGateRoute(
            ROUTE_PLAN_UNCHANGED,
            f"plan version {short} was already read with a BLOCK: change the plan "
            "before the next run. No seat ran",
        )
    return PlanGateRoute(ROUTE_SEAT_ROUND, f"plan version {short} has no BLOCK on record, so its seat reads it")


def record_round(
    seat_ledger_path: Optional[Path],
    *,
    track_id: str,
    project_id: str,
    round_number: int,
    outcome: str,
    model: str = "",
    timestamp: Optional[str] = None,
    governance_variant: str = "",
    gov_trace: str = "",
    scored_seats: int = 0,
    plan_sha256: str = "",
    seat_verdicts: Optional[List[Dict[str, Any]]] = None,
    single_vendor: Optional[Mapping[str, Any]] = None,
) -> bool:
    """Append a ``plan_gate_round`` record to the seat ledger.

    The record carries the round number, the outcome of that round
    (``panel`` for a seat round), the model that decided it, and — since 2026-08-15 —
    the governance decision that sized the round: ``governance_variant`` (the
    seat-ladder variant that determined which seats the plan-gate got) and
    ``gov_trace`` (the human-readable derivation: weight, new-feature flag,
    seat count, chosen-by, and any operator override direction). The variant is
    the OUTCOME; the trace is the REASON. Both are needed to reconstruct the
    decision after the fact — a variant alone says which ladder step fired, but
    not why (derived vs operator override, upgrade vs downgrade).

    Missing-vs-empty is deliberately "always present, empty string when none":
    both fields are written on EVERY round record, and an empty value means "no
    governance decision was derived for this round". A record MISSING the field is
    an older-schema record, not a same-schema empty one — the distinction is
    load-bearing for a later sweep that diffs old vs new records.

    ``scored_seats`` (OI-1280) follows the same always-present contract: how many
    panelists in THIS round produced a readable verdict
    (``plan_gate_panel.count_scoring_seats`` over the round's result). ``0`` is a
    real, recorded fact — "this round was run and nobody read the plan". The
    field is absent on
    every record written before 2026-09-06, and ``plan_versions`` treats that
    absence as unknown rather than as a recorded zero.

    ``plan_sha256`` and ``seat_verdicts`` (P2) follow the same always-present
    contract: the hash of the plan the round read (``plan_sha256()``), and each
    seat's verdict on it (``plan_gate_panel.seat_verdicts_of``). ``route_plan_gate``
    reads both: a BLOCK holds for the plan version it was given on. A record MISSING the
    hash was written before P2 and counts as one plan version of its own.

    ``single_vendor`` (ADR-131) is the exception: its fields are in the record only when
    the project has one vendor.

    Append-only and hash-chained via ``append_chained_entry`` (the same
    primitive the seat records use), so the round history is tamper-evident
    alongside the seat verdicts. Best-effort and non-raising: round persistence
    must never break the gate it hangs off (same contract as
    ``_emit_seat_records``).

    Returns True when a record was appended, False when no ledger path was
    given or the append failed (the caller treats False as "not recorded" and
    surfaces it, never as a silent success).
    """
    ledger = _round_ledger_path(seat_ledger_path)
    if ledger is None:
        return False
    try:
        from ndjson_hash_chain import append_chained_entry  # noqa: PLC0415
        record = {
            "type": ROUND_RECORD_TYPE,
            "track_id": track_id,
            "project_id": project_id,
            "round": int(round_number),
            "outcome": outcome,
            "model": model,
            "governance_variant": governance_variant,
            "gov_trace": gov_trace,
            SCORED_SEATS_KEY: max(0, int(scored_seats)),
            "plan_sha256": plan_sha256,
            "seat_verdicts": list(seat_verdicts or []),
            "recorded_at": timestamp or datetime.now(timezone.utc).isoformat(),
            **(single_vendor or {}),
        }
        append_chained_entry(ledger, record)
        return True
    except Exception:  # vnx-silent-except: round persistence must never break the gate
        return False


# ---------------------------------------------------------------------------
# Shared with the review-cap tiebreaker (ADR-041)
# ---------------------------------------------------------------------------

def _disarm_fences(text: str) -> str:
    """Text embedded in a tiebreaker brief, with both plan-gate fences broken.

    Echoed into the tiebreaker's own report, an intact fence in it could be read
    back as a decision; a space after the backticks breaks the exact opener both parsers match.
    """
    for fence in (TIEBREAKER_FENCE, pgp.VERDICT_FENCE):
        text = text.replace("```" + fence, "``` " + fence)
    return text


def _book_tiebreaker_attempt(
    provider: str,
    requested_model: Optional[str],
    *,
    execution_id: str,
    dispatch_id: str,
    started: datetime,
    ended: datetime,
    error: Optional[BaseException],
    data_dir: Optional[str],
    project_id: Optional[str] = None,
    producer: str,
    report_text: str = "",
) -> None:
    """Book this tiebreaker call as one cost-ledger line (K3-1b), or none with no store.

    The tiebreaker's run ends here: one governed dispatch, one report, and no
    usage accounting anywhere below it. Its identity is the run's own
    ``execution_id``, minted before the call; provider and model come from what
    the runner launched (the registry-resolved lane model, ADR-036), never a
    model named in the decision text. A raised call is a door refusal when its
    text carries the door's code (books zero); any other raised call started and
    lost its answer (books unknown). Best-effort: a decision is never the
    ledger's to lose (one WARNING, never a raise).

    No ``project_id`` means the tenant of the store the line is written INTO —
    ``Path(data_dir) / "state"`` — never the ambient ``VNX_PROJECT_ID``
    (ADR-007, the resolution ``panel_leg_cost.project_id_for`` uses).
    """
    if not data_dir:
        return
    try:
        import harness_run_cost  # sibling module
        import panel_leg_cost  # sibling module
        from provider_costs import costs_path_in

        refusal = harness_run_cost.door_refusal_reason(error) if error is not None else None
        run = harness_run_cost.AttemptRun(
            provider=provider,
            model=harness_run_cost.lane_model(provider, requested_model),
            execution_id=execution_id, started=started, ended=ended,
            outcome=(harness_run_cost.ATTEMPT_REFUSED if refusal else harness_run_cost.ATTEMPT_RAN),
            reason=refusal or ("tiebreaker_dispatch_error" if error is not None else ""),
            **{"token_usage": panel_leg_cost.harness_report_token_usage(
                report_text, provider=provider, dispatch_id=dispatch_id,
            )},
        )
        harness_run_cost.record_attempt_run(
            run,
            project_id=project_id or harness_run_cost.ledger_project_id(Path(data_dir) / "state"),
            producer=producer, ref=dispatch_id, role="tiebreaker",
            ledger_path=costs_path_in(Path(data_dir)),
        )
    except Exception as exc:  # vnx-silent-except: a tiebreaker's cost line never fails the tiebreaker
        logger.warning(
            "plan_gate_tiebreaker: attempt %s not booked (%s): %s",
            dispatch_id, type(exc).__name__, exc,
        )


class _open_items_store_override:
    """Temporarily repoint ``open_items_manager``'s module-level store paths.

    The manager resolves ``STATE_DIR`` at import time from CWD and derives
    ``OPEN_ITEMS_FILE`` / ``DIGEST_FILE`` / ``MARKDOWN_FILE`` / ``AUDIT_LOG``
    from it. The functions read those globals at call time, so swapping them
    here takes effect for the duration of the ``with`` block and is restored
    on exit (also on exception). ``None`` for ``state_dir`` makes this a no-op
    so the production path (CWD resolution) is untouched.

    It patches the module its caller (``review_cap_aftermath``) consumes, and
    only for the call's lifetime.
    """

    _DERIVED = ("OPEN_ITEMS_FILE", "DIGEST_FILE", "MARKDOWN_FILE", "AUDIT_LOG")

    def __init__(self, oim_module: Any, state_dir: Optional[str]) -> None:
        self._oim = oim_module
        self._state_dir = state_dir
        self._saved: Dict[str, Any] = {}

    def __enter__(self) -> "_open_items_store_override":
        if self._state_dir is None:
            return self
        from pathlib import Path as _P  # noqa: PLC0415
        new_state = _P(self._state_dir)
        # Save + repoint STATE_DIR first (the lock + mkdir read it).
        self._saved["STATE_DIR"] = self._oim.STATE_DIR
        self._oim.STATE_DIR = new_state
        for key in self._DERIVED:
            self._saved[key] = getattr(self._oim, key)
            # Each derived path is <STATE_DIR>/<filename>; keep the same name.
            setattr(self._oim, key, new_state / getattr(self._oim, key).name)
        return self

    def __exit__(self, *exc: Any) -> None:
        if self._state_dir is None:
            return
        for key, val in self._saved.items():
            setattr(self._oim, key, val)
