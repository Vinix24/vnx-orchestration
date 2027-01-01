#!/usr/bin/env python3
"""plan_gate_panel.py — the PM-skill plan-first gate (governed worker path).

A feature's PLAN (not its code) is reviewed BEFORE any implementation. This
module runs that review:

    plan doc + rubric  ->  the default seat (codex), via its governed lane
                       ->  BLOCK? the escalation seat (opus) reads the same plan
                       ->  parse each seat's structured verdict
                       ->  a seat that reviewed in PROSE gets one cheap second
                           extraction on the same lane before any re-dispatch
                       ->  apply the panel pass/fail rule (PM-SKILL)
                       ->  PASS | REVISE | INFRA_FAIL (0 readable verdicts —
                           an infrastructure outcome, never a plan judgment)

The caller (``planning_cli plan-gate run``) resolves the ``OI-PLAN-<track>``
blocker on PASS, which — via ``track_reconciler`` — flips the track's
``derived_status`` away from ``blocked`` and lets ``deliverable promote`` proceed.

The roster keeps ONE seat per provider family: two seats that resolve to the
same registry family (``seat_family``) would count one vendor twice, so the
loader refuses such a config at load time, naming both seats.

Panel composition (operator decision 2026-10-17, P2): ONE seat reads the plan,
the configured ``default_seat`` (codex). A second seat, ``escalation_seat``
(opus), reads the same plan in the same run when the first returns BLOCK, or
from the start when the plan's dispatch paths fall in the schema or security
class (P1) or in an irreversible category (ADR-030, amendment 2026-10-25),
``second_seat_from_start``. Both labels live in
``configs/plan_gate_panel.yaml``; ``--panel-seats`` replaces the composition for
one run (``compose_panel``).

The operator's provider switch (``provider_switch``) then removes every seat whose
provider family is switched off for the track's project, before anything is
dispatched (``apply_provider_switch``). A removed seat is named in the run output
and the decision text, is never booked, and nothing takes its place. Below the
floor of the seats the run was entitled to (``panel_floor``) the run refuses.

Every lane routes through ``provider_dispatch.py``, so the provider constraints are
enforced by construction (kimi-via-cli-only, zai-via-openrouter-only,
no-anthropic-sdk) and each panelist emits a governed report -> receipt: the gate
that gates everything is itself in the audit trail.

Per-seat verdicts are appended to ``.vnx-attest/plan-gate-seats.ndjson`` (the same
append-only, hash-chained ledger pattern as the ``plan_gate_pass`` evidence record)
so the effectiveness probe can see whether every seat responded and what each one
said — previously only the final resolved record survived the run (OI-888).
"""
from __future__ import annotations

import json
import logging
import re
import os
import subprocess
import sys
import tempfile
import uuid
import warnings
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional

import dispatch_worktree_isolation

# R6 (OI-2039): a seat whose report carries no verdict fence may still have its
# verdict in its final answer, the result event of its archived event stream.
# A claude seat's stream is archived when its run ends (_archive_seat_stream).
import event_store
import final_answer_verdict
import gate_status  # K3-2b: the ONE execution-id minter and format check
import provider_switch
import review_content_check

# GE-5a / ADR-046 §4: the dispatcher wiring and the report reader are the one
# GovernedLane adapter (governed_lane.py) the review gates share. Imported back
# under their historical names so every caller — glm_gate, kimi_gate,
# gate_runner, the review-cap tiebreaker, panel.py and run_panel itself — keeps working
# without a change. The INTERIM side-door marker travels with the function
# (its docstring in governed_lane.py).
from governed_lane import _make_default_dispatcher, read_report as _read_report

logger = logging.getLogger(__name__)

HERE =Path(__file__).resolve().parent
PROVIDER_DISPATCH = HERE / "provider_dispatch.py"
_SCRIPTS_DIR = HERE.parent
PANEL_CONFIG_RELATIVE_PATH = Path("configs") / "plan_gate_panel.yaml"

# OI-1066: the stable, greppable marker dispatch_govern stamps into every body it
# fabricates itself (a lane that timed out, errored, or never authored a report).
# Imported rather than re-declared so the panel's detection and the writer's stamp
# can never drift apart. A report carrying this marker never reached a worker, so
# it produced no verdict — the seat is "no verdict because the lane never
# delivered", NOT "the lane answered but its fence wouldn't parse" (parse_error).
# The import is defensive: in a stripped test context where dispatch_govern is not
# importable, fall back to the literal so detection still works (the writer and the
# detector stay in sync in production; the literal here is the same string).
try:
    from dispatch_govern import SYNTHESIZED_REPORT_MARKER  # noqa: PLC0415
except Exception:  # vnx-silent-except: keep the panel importable without govern
    SYNTHESIZED_REPORT_MARKER = "VNX_SYNTHESIZED_REPORT_BY_GOVERNANCE"

# OI-2066: the lane's own statement that its deadline cut a seat off. The same
# reader the review gates use, so a seat and a gate can never read a cut-off
# report differently.
from gate_lane_contract import lane_deadline_detail

# The three keys every seat declares. Kept as a tuple so the loader and its
# validation stay in lock-step — a drift here would silently change what counts
# as a well-formed seat.
_SEAT_KEYS: tuple[str, ...] = ("label", "provider", "model_arg")

# Minimum meaningful characters (whitespace-stripped) a track's goal_state must
# carry when `plan-gate run` is invoked WITHOUT --doc. This is an emptiness
# floor on the goal field ALONE, not a plannability test: the goal is combined
# with the track's deliverables (see planning_cli.resolve_plan_source) to form
# the reviewed plan text, and a track with zero deliverables is refused
# separately for that reason regardless of how thick the goal is.
# The value is overridable in configs/plan_gate_panel.yaml (`goal_min_chars`),
# never hardcoded at the call site — a fixed literal here would let the config
# drift silently (see load_goal_min_chars).
DEFAULT_GOAL_MIN_CHARS = 200

# Per-seat verdict ledger (OI-888): one append-only, hash-chained record per
# panelist per run, under the repo's .vnx-attest/ dir next to the plan_gate_pass
# evidence ledger. Read by the plan-gate effectiveness probe.
SEAT_LEDGER_RELPATH = ".vnx-attest/plan-gate-seats.ndjson"
SEAT_RECORD_TYPE = "plan_gate_seat"

# Claude is NOT a provider-lane provider — provider_dispatch refuses it. A claude seat
# runs on the HEADLESS lane: `claude -p` through the door's own ClaudeSubprocessAdapter,
# in the shared checkout (a plan review reads; it never commits). Billing stays on the
# Max SUBSCRIPTION — measured 2026-08-11 from the auth state (no ANTHROPIC_API_KEY /
# ANTHROPIC_BASE_URL, keychain subscriptionType: max) — and the single-entry door has
# routed claude through this lane by default since A2 (2026-08-26).
#
# Until 2026-09-07 these seats ran on the TMUX-SPAWN lane instead, on the premise that
# headless `claude -p` "bills API credits post-cutover". That premise was never true:
# Anthropic never carried out that cutover. And the lane cost the gate its claude
# verdict — bracketed-paste delivery handed the worker only the LAST LINE of the
# instruction ("...as the very last step."), three times on 2026-09-06, so the opus seat
# asked what it was supposed to do and then sat there until its deadline (906s, 907s,
# 2400s). Every plan-gate with a claude seat that day ended without that seat's verdict
# and was decided by the tiebreaker.
_CLAUDE_PROVIDERS = {"claude"}

# The lane label stamped on a claude seat's receipt — the same string the door's
# headless lane uses (dispatch_envelope.run_envelope_headless_plan), so a seat receipt
# and a door receipt name the same lane instead of two.
_HEADLESS_LANE = "claude_headless"

# The terminal every panel seat books its lane work under. The provider branch below
# passes it as --terminal-id, so seat receipts from both lanes land under one name rather
# than splitting the audit trail by lane. event_store keeps its live stream per run
# (OI-2115), so seats running at the same time never share one stream.
_PANEL_TERMINAL_ID = event_store.HARNESS_SEAT_TERMINAL

# The terminal a PARENT-side reap of a provider seat's worktree files its
# provider_teardown_worktree event under (_run_provider_lane_child). Deliberately not
# _PANEL_TERMINAL_ID: that is the seat's own terminal, where the child records its own
# teardown. A reap by the parent means the child never reached that teardown (killed on
# timeout), and a terminal of its own keeps that visible. The event itself is unchanged:
# remove_dispatch_worktree builds it, this only names the stream
# (<data_dir>/events/archive/plan-gate-parent/<dispatch_id>.ndjson, archived right after the write).
_PARENT_REAP_TERMINAL_ID = "plan-gate-parent"

# The seat roster a run picks from: (label, provider string, model_arg), one per provider
# family (Anthropic / Moonshot / Zhipu / DeepSeek / OpenAI). A plan-gate run uses the
# default seat and, on BLOCK, the escalation seat (compose_panel); an operator names any
# other seats with --panel-seats.
# NOTE: a panelist that flakes (a down proxy, an uninstalled CLI, or an unparseable verdict) is
# RETRIED once (PANEL_RETRY_COUNT, see run_panel) and, if it still yields no readable verdict,
# ABSTAINS as a non-scoring lane instead of vetoing — so a single down lane no longer forces a
# REVISE (apply_panel_rule's liveness quorum). Keep every provider here runnable anyway; the
# retry only rescues transient flakes. glm-harness requires the local litellm proxy on :4141.
def _codex_registry_default() -> str:
    from providers import provider_registry
    return provider_registry.CODEX_REGISTRY_DEFAULT


_DEFAULT_PANEL_SEATS: List[Dict[str, str]] = [
    {"label": "opus", "provider": "claude", "model_arg": "opus"},
    {"label": "kimi", "provider": "kimi", "model_arg": "kimi-k3"},
    {"label": "glm-5.2-harness", "provider": "glm-harness", "model_arg": "glm-5.2"},
    {"label": "deepseek", "provider": "deepseek-harness", "model_arg": "deepseek-v4-pro"},
    {"label": "codex", "provider": "codex", "model_arg": _codex_registry_default()},
    # gemini is intentionally omitted until the `gemini` CLI is installed: an unrunnable
    # panelist emits no verdict, which the fail-safe rule turns into an unconditional REVISE.
]


def resolve_codex_seat_models(seats: List[Dict[str, str]]) -> List[Dict[str, str]]:
    """Copy of *seats* with every codex seat that asks for the registry default resolved.

    The codex model is read from ``openai.default_model`` when the panel is built,
    never at import time and never from a name written in this module (OI-2062). A
    seat that names its own model keeps it. When the registry cannot give a model the
    seat keeps the marker and carries the resolver's message in ``model_error``:
    ``_dispatch_one`` then abstains that one seat under ``model_unresolved`` instead
    of the whole panel failing to build.
    """
    from providers import provider_registry
    resolved: List[Dict[str, str]] = []
    for seat in seats:
        seat = dict(seat)
        if seat["provider"] == "codex" and seat["model_arg"] == provider_registry.CODEX_REGISTRY_DEFAULT:
            try:
                seat["model_arg"] = provider_registry.resolve_codex_model()
            except provider_registry.CodexModelResolutionError as exc:
                seat["model_error"] = str(exc)
        resolved.append(seat)
    return resolved


def default_panel() -> List[Dict[str, str]]:
    """The shipped five-seat roster, with the codex model resolved from the registry.

    Holds the same one-seat-per-family invariant ``load_panel_seats`` enforces:
    the config's fallback must not seat two votes from one vendor either, so an
    edit to the code constant fails loud exactly where a config edit would.
    """
    _refuse_shared_families(_DEFAULT_PANEL_SEATS)
    return resolve_codex_seat_models(_DEFAULT_PANEL_SEATS)

VERDICT_FENCE = "vnx-plan-verdict"

# ---------------------------------------------------------------------------
# Seat status (OI-1434) — WHY a seat did or did not score, by name.
#
# Before this, an EMPTY report and a report carrying a full prose review with no
# verdict fence both came back as ``parse_error=True``. Only the free-text
# rationale ("empty report" vs "no verdict block found") told them apart, and the
# decision rule read neither: both fell into the same non-scoring "abstained"
# bucket. A seat that had reviewed the entire plan and written "Verdict: revise"
# in prose counted exactly like a seat that returned nothing at all.
#
# Measured on track ``review-gate-kimi-codex-glm`` (2026-08-22, runs at 10:31 and
# 10:35): "only 1 readable verdict(s) of 3 - below quorum" on a panel where two
# seats had in fact delivered a complete review — see
# ``tests/fixtures/plan_gate_prose_report_20260822.md``.
#
# ``seat_status`` is carried on ``PanelistResult``, named in the decision
# rationale, and persisted in the seat ledger, so "empty" and "unreadable" can
# never again share one word.
SEAT_SCORED = "scored"                                    # the seat's own report carried a readable verdict
SEAT_SCORED_VIA_REEXTRACTION = "scored_via_reextraction"  # readable only after the second extraction
SEAT_SCORED_VIA_FINAL_ANSWER = "scored_via_final_answer"  # the report had no fence; the run's final answer had a readable one (R6)
SEAT_NO_REPORT = "no_report"                              # the lane returned an empty body
SEAT_PROSE_NO_FENCE = "prose_no_fence"                    # real content, zero verdict fences
SEAT_UNPARSEABLE_FENCE = "unparseable_fence"              # a fence exists, no body parses into a verdict
SEAT_LANE_NO_ANSWER = "lane_no_answer"                    # governance synthesized the body (timeout/error/no file), or the lane's own deadline cut it off
SEAT_DISPATCH_FAILED = "dispatch_failed"                  # the dispatch call itself raised
SEAT_MODEL_UNRESOLVED = "model_unresolved"                # codex seat: the registry gave no model, nothing was dispatched (OI-2062)

# The statuses that COUNT toward the panel's quorum and its pass/fail arithmetic.
# Everything else is non-scoring. Membership is the single source of truth — the
# rule below asks this set, never a list of flags.
SCORING_SEAT_STATUSES: frozenset = frozenset({
    SEAT_SCORED, SEAT_SCORED_VIA_REEXTRACTION, SEAT_SCORED_VIA_FINAL_ANSWER,
})

SEAT_STATUSES: frozenset = frozenset({
    SEAT_SCORED, SEAT_SCORED_VIA_REEXTRACTION, SEAT_SCORED_VIA_FINAL_ANSWER,
    SEAT_NO_REPORT, SEAT_PROSE_NO_FENCE,
    SEAT_UNPARSEABLE_FENCE, SEAT_LANE_NO_ANSWER, SEAT_DISPATCH_FAILED,
    SEAT_MODEL_UNRESOLVED,
})

# The second-extraction deadline (OI-1434). Deliberately an order of magnitude
# below DEFAULT_SEAT_TIMEOUT_SECONDS: the re-extraction re-reads a report that
# already exists and emits one small JSON block — it does no review work, so a
# lane that cannot answer that in two minutes is not going to answer at all.
DEFAULT_REEXTRACTION_TIMEOUT_SECONDS = 120

# At most ONE re-extraction per seat per round. The budget is spent on the first
# prose-no-fence report and is NOT refilled by the retry: a lane that answers in
# prose twice has answered the question about its formatting.
REEXTRACTION_BUDGET_PER_SEAT = 1


def _default_panel_config_path() -> Path:
    """The on-disk seat-list config resolved the same way as the other fabric
    configs (``configs/plan_gate_panel.yaml`` at the repo root / central install
    root), never from this module's own location — a central install pins
    ``__file__`` inside a read-only version tree."""
    return _SCRIPTS_DIR.parent / PANEL_CONFIG_RELATIVE_PATH


def _valid_provider_strings() -> List[str]:
    """The closed set of legal ``provider`` strings (members of the ``Provider``
    enum in dispatch_spec). Resolved lazily so this module stays importable when
    dispatch_spec is not on the path yet, and so a future enum edit is picked up
    without touching this loader."""
    from dispatch_spec import Provider  # noqa: PLC0415
    return [p.value for p in Provider]


# LANE registry key -> VENDOR family. The enforcer's key is a ROUTE identity
# (which lane/model block a provider string dispatches through), so one vendor
# can surface under two keys: Moonshot's Kimi models live under both the
# ``kimi_cli`` lane and the ``moonshot`` litellm block. The seat family is a
# VENDOR identity, so the lane key folds to its vendor key here and nowhere
# else — ``_registry_key_for`` keeps its route keys for the code that routes on
# them.
_LANE_KEY_VENDOR = {"kimi_cli": "moonshot"}


def seat_family(provider: str) -> str:
    """The provider FAMILY a seat's ``provider`` string belongs to.

    Two seats in one family are two votes from one vendor, so the panel may seat
    at most one per family. The family is the wave7 registry key the constraint
    enforcer already assigns (ADR-036: ``claude`` -> ``anthropic``, ``codex`` ->
    ``openai``, ``glm-harness`` and ``litellm:zai`` -> ``zai``), imported rather
    than re-tabulated here so a new provider alias cannot slide a second seat on
    the same vendor past the loader with a second mapping table that drifts.

    A trailing ``_harness`` is folded away because it names a LANE, not a vendor:
    ``deepseek-harness`` -> ``deepseek_harness`` and ``litellm:deepseek`` ->
    ``deepseek`` bill the same provider and must count as one family. The same
    lane-vs-vendor split puts ``kimi`` (``kimi_cli``) and ``litellm:moonshot``
    (``moonshot``) on one vendor, so ``_LANE_KEY_VENDOR`` folds that lane key to
    its vendor key after the ``_harness`` fold.

    Fails CLOSED: a provider whose family cannot be read raises instead of
    returning an empty placeholder — two unplaceable seats would otherwise
    compare equal for the wrong reason, and one unplaceable seat beside a real
    one would pass a distinctness check that never actually read its family.
    """
    from providers.constraint_enforcer import _registry_key_for  # noqa: PLC0415

    family = (_registry_key_for(str(provider or ""), None) or "").strip().lower()
    if family.endswith("_harness"):
        family = family[: -len("_harness")]
    family = _LANE_KEY_VENDOR.get(family, family)
    if not family:
        raise ValueError(
            f"plan-gate panel: cannot resolve the provider family of {provider!r} — "
            f"a seat whose family is unreadable cannot be proven to sit alone"
        )
    return family


def _refuse_shared_families(seats: List[Dict[str, str]]) -> None:
    """Refuse a seat list in which two seats read from one provider family.

    Runs on seats ``_validate_seat`` already accepted, so a malformed seat keeps
    its own, more specific error. Raises ``ValueError`` naming BOTH seats, both
    provider strings and the shared family: a config that seats one vendor twice
    is a miscount, and a miscount must surface at load time, never as a second
    "independent" vote at verdict time.
    """
    seat_of_family: Dict[str, Dict[str, str]] = {}
    for seat in seats:
        family = seat_family(seat["provider"])
        first = seat_of_family.get(family)
        if first is None:
            seat_of_family[family] = seat
            continue
        raise ValueError(
            f"plan-gate panel: seats {first['label']!r} and {seat['label']!r} share "
            f"provider family {family!r} ({first['provider']}, {seat['provider']}); "
            f"each seat must come from a different provider family"
        )


def _validate_seat(seat: Any, index: int, valid_providers: List[str]) -> Dict[str, str]:
    """Validate ONE seat from the config. Raises ``ValueError`` loud when the
    seat is malformed — never silently drops it, because a dropped seat reads as
    an abstention and turns into a REVISE via the fail-safe rule."""
    if not isinstance(seat, dict):
        raise ValueError(
            f"plan-gate panel seat #{index}: expected a mapping with keys "
            f"{list(_SEAT_KEYS)}, got {type(seat).__name__}"
        )
    missing = [k for k in _SEAT_KEYS if k not in seat]
    if missing:
        raise ValueError(
            f"plan-gate panel seat #{index} (label={seat.get('label', '<none>')!r}): "
            f"missing required key(s) {missing} — each seat needs {list(_SEAT_KEYS)}"
        )
    provider = str(seat["provider"]).strip()
    if provider not in valid_providers:
        raise ValueError(
            f"plan-gate panel seat #{index} (label={seat['label']!r}): "
            f"unknown provider {provider!r}. Valid providers: {valid_providers}"
        )
    return {
        "label": str(seat["label"]),
        "provider": provider,
        "model_arg": str(seat["model_arg"]),
    }


def load_panel_seats(config_path: Optional[Path] = None, *, shared_vendor: bool = False) -> List[Dict[str, str]]:
    """Load the ordered seat list from ``configs/plan_gate_panel.yaml``.

    Falls back to ``default_panel()`` when the file is absent or unreadable (a
    missing config never breaks the gate; the code constant is the safety net).
    A present-but-invalid config fails LOUD: each seat must carry the three keys
    ``label``/``provider``/``model_arg`` and ``provider`` must be a member of the
    closed ``Provider`` enum in ``scripts/lib/dispatch_spec.py``. An invalid seat
    is never silently dropped — a dropped seat reads as an abstention and turns
    into a REVISE via the fail-safe rule, so misconfiguration must surface at
    load time, not at verdict time.

    The same holds for two seats on one provider family (``seat_family``): a
    config that seats one vendor twice is refused, naming both seats, and the
    check runs AFTER the per-seat validation so a malformed seat keeps its own
    error. ``shared_vendor`` leaves that check out, for a project with one vendor.
    """
    path = Path(config_path) if config_path is not None else _default_panel_config_path()
    if not path.is_file():
        return default_panel()
    try:
        import yaml  # noqa: PLC0415
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        warnings.warn(
            f"plan_gate_panel: failed to load {path}: {exc} — using the default panel",
            RuntimeWarning,
            stacklevel=2,
        )
        return default_panel()
    if not isinstance(loaded, dict) or "seats" not in loaded:
        warnings.warn(
            f"plan_gate_panel: {path} has no 'seats' list — using the default panel",
            RuntimeWarning,
            stacklevel=2,
        )
        return default_panel()
    raw_seats = loaded["seats"]
    if not isinstance(raw_seats, list) or not raw_seats:
        raise ValueError(
            f"plan_gate_panel: {path} 'seats' must be a non-empty list, got "
            f"{type(raw_seats).__name__}"
        )
    valid_providers = _valid_provider_strings()
    seats = [_validate_seat(s, i, valid_providers) for i, s in enumerate(raw_seats)]
    if not shared_vendor:
        _refuse_shared_families(seats)
    return resolve_codex_seat_models(seats)


def load_goal_min_chars(config_path: Optional[Path] = None) -> int:
    """The minimum goal length for ``plan-gate run`` invoked WITHOUT ``--doc``.

    Reads ``goal_min_chars`` from ``configs/plan_gate_panel.yaml`` (the same file
    and path resolution as ``load_panel_seats``). Falls back to
    ``DEFAULT_GOAL_MIN_CHARS`` when the file is absent/unreadable or the key is
    missing (a pre-existing config never breaks the gate). A present-but-invalid
    value (non-int, bool, or <= 0) fails LOUD: a silently-wrong threshold would
    either let a thin goal through to a panel it cannot inform or refuse every
    goal — both silent governance drifts, so misconfiguration must surface here.
    """
    path = Path(config_path) if config_path is not None else _default_panel_config_path()
    if not path.is_file():
        return DEFAULT_GOAL_MIN_CHARS
    try:
        import yaml  # noqa: PLC0415
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return DEFAULT_GOAL_MIN_CHARS
    if not isinstance(loaded, dict):
        return DEFAULT_GOAL_MIN_CHARS
    raw = loaded.get("goal_min_chars")
    if raw is None:
        return DEFAULT_GOAL_MIN_CHARS
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
        raise ValueError(
            f"plan_gate_panel: {path} 'goal_min_chars' must be a positive int, "
            f"got {raw!r}"
        )
    return raw


# Minimum number of DELIVERED seat reports the deliberation panel's synthesis
# stage requires before it will synthesize (OI-1154). Below this floor the
# synthesis refuses loudly rather than silently reporting over a handful of
# seats. The value is overridable in configs/plan_gate_panel.yaml
# (`synthesis_min_seats`), never hardcoded at the call site — a fixed literal in
# Python would let the config drift silently (see load_synthesis_min_seats). The
# consumer is the deliberation panel (`scripts/panel.py` wires it into
# run_deliberation), which is why this lives beside the other plan_gate_panel.yaml
# loaders even though the gate itself is in deliberation_panel.py.
DEFAULT_SYNTHESIS_MIN_SEATS = 3


def load_synthesis_min_seats(config_path: Optional[Path] = None) -> int:
    """The synthesis coverage floor, read from ``configs/plan_gate_panel.yaml``.

    Reads ``synthesis_min_seats`` from the same file and path resolution as
    ``load_panel_seats``/``load_goal_min_chars``. Falls back to
    ``DEFAULT_SYNTHESIS_MIN_SEATS`` when the file is absent/unreadable or the key
    is missing (a pre-existing config never breaks the panel). A present-but-
    invalid value (non-int, bool, or <= 0) fails LOUD: a silently-wrong floor
    would either refuse every synthesis (<= 0 never satisfies) or never refuse
    at all — both silent governance drifts, so misconfiguration must surface
    here, matching ``load_goal_min_chars``.
    """
    path = Path(config_path) if config_path is not None else _default_panel_config_path()
    if not path.is_file():
        return DEFAULT_SYNTHESIS_MIN_SEATS
    try:
        import yaml  # noqa: PLC0415
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return DEFAULT_SYNTHESIS_MIN_SEATS
    if not isinstance(loaded, dict):
        return DEFAULT_SYNTHESIS_MIN_SEATS
    raw = loaded.get("synthesis_min_seats")
    if raw is None:
        return DEFAULT_SYNTHESIS_MIN_SEATS
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
        raise ValueError(
            f"plan_gate_panel: {path} 'synthesis_min_seats' must be a positive int, "
            f"got {raw!r}"
        )
    return raw


def filter_panel_seats(
    seats: List[Dict[str, str]], labels: List[str]
) -> List[Dict[str, str]]:
    """Filter the configured seat list to ``labels`` for a single run.

    An unknown label fails loud listing the configured labels so the operator
    sees what is available instead of running a partial panel silently. Order
    follows the configured list (not the requested order) so a run's panel
    composition stays stable and auditable against the config.
    """
    configured = {s["label"]: s for s in seats}
    unknown = [lbl for lbl in labels if lbl not in configured]
    if unknown:
        raise ValueError(
            f"plan-gate panel: unknown --panel-seats label(s): {unknown}. "
            f"Configured labels: {list(configured.keys())}"
        )
    # Order follows the configured list, not the requested order, so a run's
    # panel composition stays stable and auditable against the config.
    wanted = set(labels)
    return [s for s in seats if s["label"] in wanted]


# ---------------------------------------------------------------------------
# Panel composition (operator decision 2026-10-17, P2): one seat, a second on BLOCK.
#
# Until P2 the governance variant sized the panel (0 to 3 seats) and every new
# feature got all five. The 17-10 measurement: codex alone landed on the panel's
# outcome in 35 of 36 runs, and codex does not draw on the Claude session limit.
# So a run has ONE default seat. The escalation seat reads the same plan only
# when the default seat returns BLOCK, the one verdict that says the plan is
# unsafe to build as written. The variant still lands in the trace and the
# round record; it no longer decides how many seats sit.
# ---------------------------------------------------------------------------
DEFAULT_SEAT_LABEL = "codex"
ESCALATION_SEAT_LABEL = "opus"


def panel_floor(entitled: int) -> int:
    """The readable verdicts a panel of ``entitled`` seats needs before it may certify.

    The one floor rule of the plan-gate: a multi-seat panel keeps two voices, a
    deliberate one-seat panel needs its one. ``apply_panel_rule`` applies it to the
    seats it judges, ``compose_panel`` to an operator's override, and
    ``apply_provider_switch`` to the seats a run was entitled to BEFORE a
    switched-off seat left, so a panel entitled to two or more seats never
    certifies on one voice.
    """
    return min(2, entitled)


@dataclass(frozen=True)
class PanelComposition:
    """The seats ONE plan-gate run uses, and the quorum its PASS needs.

    ``seats`` run first. ``escalation`` reads the same plan when a seat returns
    BLOCK; it is set only for the default composition, because an operator
    override runs exactly the seats it names. ``quorum`` is the number of
    readable verdicts a PASS needs: 1 for the default composition, so one
    readable PASS certifies even when a BLOCK brought a second seat in, and
    ``panel_floor(len(seats))`` for an override, the quorum the rule always had.

    ``second_seat`` (P1) names why the escalation seat sits from the start: a
    schema, security or irreversible path (``second_seat_from_start``). Both seats are then
    in ``seats``, ``escalation`` is None, and the quorum is 2, because the
    second voice is the point.
    """
    seats: List[Dict[str, str]]
    escalation: Optional[Dict[str, str]]
    quorum: int
    chosen_by: str        # "default" | "operator"
    default_label: str    # the configured default seat, named in an override's trace
    second_seat: Optional[str] = None
    profile: Optional[str] = None
    single_vendor: Optional[Dict[str, Any]] = None  # under one vendor: the fields each record of the run gets


def _profile_seat_count(profile_seats: Optional[int]) -> int:
    """The seat count a gate profile asks for; ``None`` means the profile asks for none.

    Fail-closed: anything but a positive int (a bool is not one) raises, so a malformed
    profile value cannot quietly become one seat. Only two roles exist (default and
    escalation), so a count above 2 is the same as 2.
    """
    if profile_seats is None:
        return 1
    if isinstance(profile_seats, bool) or not isinstance(profile_seats, int) or profile_seats < 1:
        raise ValueError(f"plan-gate panel: profile_seats must be a positive int, got {profile_seats!r}")
    return min(profile_seats, 2)


def load_seat_roles(config_path: Optional[Path] = None) -> Dict[str, str]:
    """The ``default_seat`` and ``escalation_seat`` labels from ``configs/plan_gate_panel.yaml``.

    Same file and path resolution as ``load_panel_seats``. An absent file or key
    falls back to codex and opus. A present value that is not a non-empty
    string, or two roles naming the same seat, fails LOUD: a run that silently
    lost its escalation seat would let a BLOCK stand on one voice.
    """
    path = Path(config_path) if config_path is not None else _default_panel_config_path()
    loaded: Any = None
    if path.is_file():
        try:
            import yaml
            loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            loaded = None
    block = loaded if isinstance(loaded, dict) else {}
    roles: Dict[str, str] = {}
    for role, fallback in (("default", DEFAULT_SEAT_LABEL), ("escalation", ESCALATION_SEAT_LABEL)):
        raw = block.get(f"{role}_seat", fallback)
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError(
                f"plan_gate_panel: {path} {role}_seat must be a seat label, got {raw!r}"
            )
        roles[role] = raw.strip()
    if roles["default"] == roles["escalation"]:
        raise ValueError(
            f"plan_gate_panel: {path} default_seat and escalation_seat must be different "
            f"seats, both are {roles['default']!r}"
        )
    return roles


_VENDOR_LANE = {"anthropic": "claude", "openai": "codex"}  # the seat provider that carries a vendor's own models


def _single_vendor_seats(
    policy: Any, configured: List[Dict[str, str]], requested: List[str], profile_seats: Optional[int],
    *, project_id: str, state_dir: Path,
) -> tuple[List[Dict[str, str]], List[str], Dict[str, Any]]:
    """The default and the escalation seat of the one vendor (ADR-131), ``requested`` in their labels, and the
    record fields. Raises before any model starts when the vendor cannot give two seats on two models.

    A seat is labelled with its model; a label from the config names the seat on the same model.
    """
    import vendor_policy
    from providers.model_normalizer import comparable_model_name

    model_of = {seat["label"]: seat["model_arg"] for seat in configured}
    for seat in configured:
        if seat["label"] in requested:
            vendor_policy.check(policy, seat["provider"])
            vendor_policy.check(policy, seat["model_arg"])
    models = vendor_policy.models_reached(
        policy.vendor, project_id=project_id, state_dir=state_dir, now=datetime.now(timezone.utc))
    made = vendor_policy.seats(policy, models, builder_model=None)
    if made.second_is == vendor_policy.SAME_MODEL:
        raise vendor_policy.VendorRefused("reading_not_accepted", (
            f"{made.first} is the only model of {policy.vendor} that answered, and the operator approval "
            "for two readings by one model (reading.accept) is not built yet"))
    given, needed = (2 if made.second else 1), max(2, profile_seats or 0)
    if made.second is None:
        raise vendor_policy.VendorRefused(
            made.reason, f"the plan-gate needs {needed} seats and {policy.vendor} can give {given}")
    if needed > given:
        raise ValueError(f"plan-gate panel: the gate profile asks for {needed} seats and {policy.vendor} can give {given}")
    seats = [{"label": m, "provider": _VENDOR_LANE[policy.vendor], "model_arg": m} for m in (made.first, made.second)]
    own = {comparable_model_name(seat["label"]): seat["label"] for seat in seats}
    labels = [own.get(comparable_model_name(model_of.get(label, label)), label) for label in requested]
    if len(set(labels)) < len(set(requested)):
        raise vendor_policy.VendorRefused("reading_not_accepted", f"--panel-seats names one model twice: {requested}")
    return seats, labels, {"single_vendor": True, "vendor": policy.vendor, "second_is": made.second_is}


def compose_panel(
    requested_labels: Optional[List[str]] = None,
    *,
    config_path: Optional[Path] = None,
    dispatch_paths: Optional[List[str]] = None,
    profile_seats: Optional[int] = None,
    profile: Optional[str] = None,
    project_id: Optional[str] = None,
    state_dir: Optional[Path] = None,
) -> PanelComposition:
    """The composition of one plan-gate run.

    Without ``requested_labels`` (no ``--panel-seats``): the default seat, the
    escalation seat for a BLOCK, quorum 1. When ``dispatch_paths`` fall in the
    schema, security or an irreversible class (``second_seat_from_start``), both seats sit from
    the start, quorum 2. ``profile_seats`` (gate profile) raises the count to
    ``max(profile_seats, 1 or 2 by path)``: the path class is a floor a profile can raise,
    never lower. ``profile`` is the label recorded on the result. With ``requested_labels``: exactly those seats in
    configured order, no escalation, quorum ``panel_floor(n)``. Both roles must name
    a configured seat whichever way the run goes, so a broken config surfaces on
    the next run, not on the first BLOCK.

    ``project_id`` and ``state_dir`` name the store whose vendor policy counts (ADR-131); a run always passes both.
    Under ``single`` the two roles come from ``_single_vendor_seats``. Without a store the policy is ``multi``.
    """
    import vendor_policy  # deferred: only a composition needs it

    wanted = _profile_seat_count(profile_seats)
    if state_dir is not None and not project_id:
        raise vendor_policy.VendorRefused("vendors_unreadable", "project_id")
    policy = vendor_policy.read(project_id, state_dir) if state_dir is not None else None
    single_vendor = None
    if policy is not None and policy.mode == vendor_policy.SINGLE:
        seats, requested_labels, single_vendor = _single_vendor_seats(
            policy, load_panel_seats(config_path, shared_vendor=True), requested_labels or [], profile_seats,
            project_id=project_id, state_dir=state_dir)
        roles = {"default": seats[0]["label"], "escalation": seats[1]["label"]}
    else:
        seats = load_panel_seats(config_path)
        roles = load_seat_roles(config_path)
    configured = [s["label"] for s in seats]
    for role, label in roles.items():
        if label not in configured:
            raise ValueError(
                f"plan-gate panel: {role}_seat {label!r} is not a configured seat. "
                f"Configured labels: {configured}"
            )
    if requested_labels:
        chosen = filter_panel_seats(seats, requested_labels)
        return PanelComposition(
            seats=chosen, escalation=None, quorum=panel_floor(len(chosen)),
            chosen_by="operator", default_label=roles["default"], profile=profile, single_vendor=single_vendor,
        )
    default = filter_panel_seats(seats, [roles["default"]])[0]
    escalation = filter_panel_seats(seats, [roles["escalation"]])[0]
    reason = second_seat_from_start(dispatch_paths)
    if reason or wanted >= 2:
        return PanelComposition(
            seats=[default, escalation], escalation=None, quorum=2,
            chosen_by="default", default_label=roles["default"], second_seat=reason,
            profile=profile, single_vendor=single_vendor,
        )
    return PanelComposition(
        seats=[default], escalation=escalation,
        quorum=1, chosen_by="default", default_label=roles["default"], profile=profile, single_vendor=single_vendor,
    )


# ---------------------------------------------------------------------------
# The provider switch (provider-schakelaar D): a switched-off seat is left out.
#
# Nothing substitutes for a switched-off seat (no paid rerouting behind the
# operator's back). The seat is removed before anything is dispatched, named, and
# never booked, so it can never become a no-verdict seat that forbids PASS. The
# floor is ``panel_floor`` over the seats the run was entitled to, so leaving a
# seat out never lowers the bar a PASS has to clear.
# ---------------------------------------------------------------------------
SWITCH_CONSUMER = "plan_gate_panel"
SWITCHED_OFF_NOTE = "left out (provider switched off)"
ATTEST_HINT = (
    "clear the gate by operator attest "
    "(`vnx horizon plan-gate attest <track> --reason <text> --approval-id <id>`)"
)


def switched_off_entry(decision: provider_switch.SwitchDecision, **identity: str) -> Dict[str, str]:
    """One left-out seat as plain strings: it lands in the run's --json output."""
    return {
        **identity,
        "provider": decision.identifier,
        "family": decision.family,
        "source": decision.source,
        "scope": decision.scope,
        "detail": decision.detail(),
    }


def switched_off_note(left_out: List[Dict[str, str]]) -> str:
    """The one line that names every left-out seat, or "" when none was left out."""
    if not left_out:
        return ""
    names = ", ".join(
        f"{seat.get('label') or seat['provider']} (family={seat['family']} source={seat['source']})"
        for seat in left_out
    )
    return f"{SWITCHED_OFF_NOTE}: {names}"


def switch_remedy(left_out: List[Dict[str, str]]) -> str:
    """What the operator can do about the left-out seats: one step per distinct cause."""
    steps: List[str] = []
    for seat in left_out:
        family, source, scope = seat["family"], seat["source"], seat["scope"]
        if source in (provider_switch.SOURCE_OVERRIDE, provider_switch.SOURCE_OVERRIDE_INVALID):
            step = f"unset {provider_switch.OVERRIDE_ENV_PREFIX}{family.upper()}"
        elif source == provider_switch.SOURCE_UNREADABLE:
            step = "`vnx providers repair`"
        elif source == provider_switch.SOURCE_UNKNOWN_IDENTIFIER:
            step = f"map {seat['provider']!r} to its family in scripts/lib/provider_switch.py"
        elif source == provider_switch.SOURCE_PROJECT:
            step = f"`vnx providers on {family} --project {scope}`"
        else:
            step = f"`vnx providers on {family}`"
            if scope != provider_switch.SCOPE_GLOBAL:
                step += f" (or with `--project {scope}` for this project only)"
        if step not in steps:
            steps.append(step)
    return "; ".join(steps)


@dataclass(frozen=True)
class SwitchedPanel:
    """A composition after the provider switch.

    ``composition`` holds the seats that remain (an escalation seat that is switched
    off is gone too). ``left_out`` names every removed seat (``switched_off_entry``
    plus ``label`` and ``role``). ``entitled`` is the seat count before removal and
    ``floor`` is ``panel_floor(entitled)``. ``refusal`` is set when the run may not
    go: an operator's ``--panel-seats`` names a switched-off seat, or fewer seats
    remain than the floor.
    """
    composition: PanelComposition
    left_out: List[Dict[str, str]]
    entitled: int
    floor: int
    refusal: str = ""

    def note(self) -> str:
        return switched_off_note(self.left_out)


def _switch_refusal(composition: PanelComposition, kept: int, left_out: List[Dict[str, str]],
                    floor: int) -> str:
    """The refusal for a composition the switch shrank, or "" when the run may go."""
    seats = [seat["label"] for seat in left_out if seat["role"] == "seat"]
    if composition.chosen_by == "operator" and seats:
        head = f"--panel-seats names switched-off seat(s): {', '.join(seats)}"
    elif kept < floor:
        head = (f"the panel is entitled to {len(composition.seats)} seat(s) and needs {floor} "
                f"readable verdict(s), but {kept} remain after the provider switch")
    else:
        return ""
    details = "; ".join(f"{seat['label']}: {seat['detail']}" for seat in left_out)
    return (f"plan-gate refused before any dispatch: {head}. Left out: {details}. No seat was "
            f"dispatched and no round was booked; the track stays blocked. To go on: "
            f"{switch_remedy(left_out)}; or {ATTEST_HINT}.")


def apply_provider_switch(composition: PanelComposition, *,
                          project_id: Optional[str]) -> SwitchedPanel:
    """Remove every seat whose provider family is switched off for ``project_id``.

    ``project_id`` is the track's project. The escalation seat is checked too: when it
    is off, the run goes without one. The floor is ``panel_floor`` over the seats the
    run was entitled to (``composition.seats`` before removal), so a panel entitled to
    two or more seats never certifies on one voice; the remaining composition keeps
    its quorum for the same reason. Nothing is substituted. With no seat switched off
    the composition comes back unchanged.
    """
    entitled = len(composition.seats)
    floor = panel_floor(entitled)
    remaining: List[Dict[str, str]] = []
    left_out: List[Dict[str, str]] = []
    escalation = composition.escalation
    roles = [(seat, "seat") for seat in composition.seats]
    if escalation is not None:
        roles.append((escalation, "escalation"))
    for seat, role in roles:
        decision = provider_switch.decide(seat["provider"], consumer=SWITCH_CONSUMER,
                                          project_id=project_id)
        if not decision.allowed:
            left_out.append(switched_off_entry(decision, label=seat["label"], role=role))
            escalation = None if role == "escalation" else escalation
        elif role == "seat":
            remaining.append(seat)
    if not left_out:
        return SwitchedPanel(composition=composition, left_out=[], entitled=entitled, floor=floor)
    return SwitchedPanel(
        composition=replace(composition, seats=remaining, escalation=escalation),
        left_out=left_out, entitled=entitled, floor=floor,
        refusal=_switch_refusal(composition, len(remaining), left_out, floor),
    )


_OPEN_FENCE ="```" + VERDICT_FENCE
_VALID_VERDICTS = {"pass", "revise", "block"}

# A dispatcher takes (provider, model_arg, instruction, dispatch_id) and returns the
# panelist's report text. Injectable so the panel logic is testable without a live model.
DispatcherFn = Callable[[str, str, str, str], str]

_PROPORTIONALITY_SKILL_PATH = HERE.parent.parent / "skills/proportionality/SKILL.md"
_FINDING_PREFIXES = ("missing_risk_class", "unjustified_mechanism", "no_removal_list")


class ProportionalityRubricError(ValueError):
    """The required proportionality rubric could not be loaded for review."""


def load_proportionality_rubric(skill_path: Optional[Path] = None) -> str:
    """Read the plan-gate sections afresh; raise ProportionalityRubricError on failure.

    Resolve beside this module, so a worktree or installed checkout uses its own
    skill, independent of the caller's cwd and ambient VNX_HOME.
    """
    path = skill_path if skill_path is not None else _PROPORTIONALITY_SKILL_PATH
    try:
        source = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ProportionalityRubricError(
            f"proportionality_rubric_unavailable: cannot read {path}: {exc}"
        ) from exc
    sections = []
    for heading in (
        "## Three questions", "## Too thin: risk classes",
        "## Overbuilt: removal-list triggers", "### 2. Plan-gate: the plan reviewer",
    ):
        depth = len(heading.split(" ", 1)[0])
        match = re.search(
            rf"^{re.escape(heading)}\n(.*?)(?=^#{{1,{depth}}} |\Z)",
            source, re.MULTILINE | re.DOTALL,
        )
        if match is None or not match.group(1).strip():
            raise ProportionalityRubricError(
                f"proportionality_rubric_invalid: {path}: missing or empty {heading}"
            )
        sections.append(match.group(0).strip())
    return "\n\n".join(sections) + "\n"


def count_blocking_findings(blocking_findings: List[str]) -> Dict[str, int]:
    """Count exact rubric prefixes plus other; raise ValueError on malformed input."""
    if not isinstance(blocking_findings, list) or any(
        not isinstance(finding, str) for finding in blocking_findings
    ):
        raise ValueError("blocking_findings must be a list of strings")
    counts = dict.fromkeys((*_FINDING_PREFIXES, "other"), 0)
    for finding in blocking_findings:
        prefix = next((p for p in _FINDING_PREFIXES if finding.startswith(p + ":")), "other")
        counts[prefix] += 1
    return counts


_VERDICT_CONTRACT = (
    "When your review is done, append EXACTLY ONE fenced block and nothing after it:\n"
    f"```{VERDICT_FENCE}\n"
    "{\n"
    '  "verdict": "pass" | "revise" | "block",\n'
    '  "blocking_findings": ["short concrete issue", "..."],\n'
    '  "rationale": "one or two sentences"\n'
    "}\n"
    "```\n"
    "verdict=block: a fundamental flaw makes the plan unsafe to build as written.\n"
    "verdict=revise: real, fixable gaps remain but the approach is salvageable.\n"
    "verdict=pass: the plan is sound enough to implement.\n"
)


# The plan doc is untrusted input inlined into each panelist's instruction. Two guards:
#  - a doc must not be able to inject its own verdict fence (verdict spoofing);
#  - a doc must not blow argv past ARG_MAX when passed as --instruction.
#
# DEFAULT_MAX_DOC_CHARS derivation (OI-858-class visibility fix, 2026-07-31): the previous
# 60_000 was a 10x-too-conservative guess. Measured on this platform (macOS):
# `getconf ARG_MAX` = 1_048_576 bytes — the ceiling execve() enforces on the COMBINED argv +
# inherited-environment size for the provider_dispatch.py subprocess this doc is inlined
# into (the claude seat instead writes the doc to a temp file and never inlines it, so
# this cap only bites the kimi/glm/deepseek/codex provider lanes). Budget:
#   - this module's own wrapper text (rubric + verdict contract + track/report boilerplate)
#     measures ~1.2k chars around the doc body — negligible;
#   - the subprocess's inherited environment measured ~3.7KB on this dev machine; budgeted
#     here at a generous 150_000 bytes so the cap stays safe on much heavier CI/dev
#     environments too;
#   - the remaining ~898_000-byte margin is divided by 2 (not 1) bytes/char as a safety
#     factor for non-ASCII plan-doc content (typographic quotes, em-dashes, arrows), which
#     costs more than 1 byte/char in UTF-8, rather than assuming pure-ASCII.
# That yields ~449k chars of headroom; DEFAULT_MAX_DOC_CHARS is set to a round 400_000 —
# 6.7x the previous cap, comfortably inside the computed margin even under the pessimistic
# 2-bytes/char assumption (400_000 * 2 = 800_000 doc bytes + 150_000 overhead = 950_000,
# still ~98KB under ARG_MAX).
DEFAULT_MAX_DOC_CHARS = 400_000
MAX_DOC_CHARS = DEFAULT_MAX_DOC_CHARS  # the cap; callers read it through _max_doc_chars()


def _max_doc_chars() -> int:
    """Effective plan-doc truncation cap: always ``DEFAULT_MAX_DOC_CHARS``."""
    return DEFAULT_MAX_DOC_CHARS


def _sanitize_doc(doc_text: str) -> str:
    # Neutralize any embedded verdict fence so a plan doc cannot spoof a PASS: a space
    # after the backticks breaks the exact ```vnx-plan-verdict opener parse_verdict matches.
    safe = doc_text.replace("```" + VERDICT_FENCE, "``` " + VERDICT_FENCE + " (neutralized)")
    limit = _max_doc_chars()
    if len(safe) > limit:
        safe = safe[:limit] + f"\n\n[... plan doc truncated at {limit} chars for the gate ...]"
    return safe


def _doc_truncation_info(doc_text: str) -> Dict[str, Any]:
    """Whether ``_sanitize_doc`` will truncate this doc when inlined into a panelist
    instruction, and by how much.

    Mirrors ``_sanitize_doc``'s length check EXACTLY (same verdict-fence neutralization,
    same effective cap) so the info reported here can never drift from what actually gets
    truncated. This is the fix for the silent-partial-read defect: a gate that only reads
    part of its input must say so in the verdict it hands back, not just in the panelist's
    own prompt — see ``run_panel``, which attaches this to the top-level result and folds a
    note into the summary rationale whenever ``truncated`` is True.
    """
    safe = doc_text.replace("```" + VERDICT_FENCE, "``` " + VERDICT_FENCE + " (neutralized)")
    limit = _max_doc_chars()
    original_chars = len(safe)
    truncated = original_chars > limit
    return {
        "truncated": truncated,
        "original_chars": original_chars,
        "kept_chars": min(original_chars, limit),
        "limit_chars": limit,
    }


# P2 (operator decision 2026-10-17): the plan-gate judges the architecture of the
# plan. Line-level and test-level review belongs to the builder and to codex in
# the PR review, where the code exists to check it against.
_RUBRIC = (
    "Judge the plan on four things:\n"
    "1. Scope: is the problem real and stated, and does the plan solve that problem "
    "and no more?\n"
    "2. PR split: is each deliverable a small, independently shippable PR, task_class "
    "tagged, in an order that works?\n"
    "3. Decisions and ADRs: are the design decisions named, does each decision that "
    "needs an ADR get one, and does a change to a central-DB table carry a composite "
    "key over project_id (ADR-007)?\n"
    "4. Feasibility: can it be built as written, are the real risks named with a "
    "mitigation, and is the quality floor per deliverable sane?\n\n"
    "Do not review line numbers or test details: the builder and codex check those in "
    "the PR review.\n"
    "Be a skeptic. Surface concrete, fixable gaps. Do not rubber-stamp.\n"
)


def build_plan_review_instruction(doc_text: str, track_id: str) -> str:
    """Render the plan-review instruction handed to each panelist (inline-doc form).

    Used by provider lanes (kimi, glm) where the instruction is passed as a
    subprocess argument and the full inline doc is acceptable.  The claude seat
    uses ``build_plan_review_instruction_fileref`` instead so the ~50k-char
    doc body never inflates the instruction string.
    """
    doc_text = _sanitize_doc(doc_text)
    return (
        f"You are an independent plan reviewer for track {track_id}. Review the "
        "IMPLEMENTATION PLAN below. The plan only — no code exists yet.\n\n"
        + _RUBRIC
        + "\n" + load_proportionality_rubric()
        + "\n----- PLAN UNDER REVIEW -----\n"
        f"{doc_text}\n"
        "----- END PLAN -----\n\n"
        + _VERDICT_CONTRACT
    )


def build_plan_review_instruction_fileref(
    doc_path: str, track_id: str, report_path: str
) -> str:
    """Render the plan-review instruction for the claude seat.

    The plan doc is passed by FILE REFERENCE (not inlined) so the instruction
    string stays short. It was written for the tmux lane, where a ~50k-char body
    took >120s to ingest and tripped the WORK_START_GATE timeout; it survives the
    move to the headless lane because a short prompt argument is worth having
    there too — the seat reads the plan from disk with the tool it already has.

    ``report_path``: the absolute path where the worker MUST write its report.
    This makes the expectation explicit so the worker does not have to guess the
    unified_reports location, and govern() can find the authored file.
    """
    return (
        f"You are an independent plan reviewer for track {track_id}.\n\n"
        f"Read the IMPLEMENTATION PLAN from this file:\n\n"
        f"  {doc_path}\n\n"
        "Review the plan only — no code exists yet.\n\n"
        + _RUBRIC
        + "\n" + load_proportionality_rubric()
        + "\n"
        + _VERDICT_CONTRACT
        + f"\n\nREPORT FILE (MANDATORY): Write your complete review — including the "
        f"```{VERDICT_FENCE}``` block at the end — to this exact file path:\n\n"
        f"  {report_path}\n\n"
        "Do NOT write to any other path. The panel reads only that file. "
        "Your review is not recorded unless it lands there with the verdict fence intact."
    )


def build_generic_fileref_instruction(doc_path: str, report_path: str) -> str:
    """Render a generic (NON-plan-review) file-ref instruction for the claude seat.

    OI-811: ``_make_default_dispatcher`` is reused by callers whose instruction is NOT a
    plan review — e.g. the deliberation panel's diverge/contrarian/verify/synthesis
    stages. Wrapping their prompt in ``build_plan_review_instruction_fileref`` (which
    tells the worker "you are an independent plan reviewer... review the IMPLEMENTATION
    PLAN") caused a plan-reviewer-role worker to correctly reject the file as not a plan,
    corrupting the panel stage. This variant carries the file-ref benefit (a short
    instruction string, whatever the size of the referenced prompt) WITHOUT the
    plan-review framing — the worker is simply told to follow the referenced instruction
    and write its response to ``report_path``.
    """
    return (
        f"Read your complete instruction from this file:\n\n"
        f"  {doc_path}\n\n"
        "Follow it in full.\n\n"
        f"REPORT FILE (MANDATORY): Write your complete response to this exact file path:\n\n"
        f"  {report_path}\n\n"
        "Do NOT write to any other path. The caller reads only that file."
    )


def build_verdict_reextraction_instruction(report_text: str) -> str:
    """Render the SECOND-EXTRACTION instruction for a seat that reviewed in prose (OI-1434).

    The seat already did the expensive work: it read the plan and formed a judgment. What
    is missing is only the machine-readable block. So this instruction asks for exactly
    that and nothing else — no re-review, no new findings, no change of opinion. The seat's
    OWN report is the sole input.

    The report is passed through ``_sanitize_doc``, the same neutralization the untrusted
    plan doc gets. Two reasons, both load-bearing:

      - a fence in the input is disarmed, so the block ``parse_verdict`` reads back can only
        have come from the re-extraction itself and never be an echo of the input. On the
        live path the input provably carries no fence (that is what ``prose_no_fence``
        means), but the guard must not depend on the caller having checked — the moment this
        is reused for a seat whose report DOES carry a fence, the spoofing hole would be
        wide open;
      - the length cap keeps the instruction inside ARG_MAX on the provider lanes, which
        pass it as a subprocess argument.
    """
    safe = _sanitize_doc(report_text)
    return (
        "You already reviewed an implementation plan and wrote the review below. Your "
        "review is complete and CORRECT — this is not a request to review anything "
        "again.\n\n"
        "The only thing missing is the machine-readable verdict block. Read your own "
        "review and emit the block that matches the judgment you ALREADY reached.\n\n"
        "Rules:\n"
        "- Do NOT change your judgment, your findings, or your reasoning.\n"
        "- Do NOT re-read or re-review the plan.\n"
        "- Do NOT add anything outside the block: no preamble, no explanation, no closing "
        "line.\n"
        "- If your review concluded the plan is sound, the verdict is pass; if it named "
        "fixable gaps, revise; if it named a fundamental flaw, block.\n\n"
        "----- YOUR REVIEW -----\n"
        f"{safe}\n"
        "----- END REVIEW -----\n\n"
        "Output EXACTLY this fenced block and nothing else:\n"
        f"```{VERDICT_FENCE}\n"
        "{\n"
        '  "verdict": "pass" | "revise" | "block",\n'
        '  "blocking_findings": ["the concrete issues your review named", "..."],\n'
        '  "rationale": "one or two sentences, taken from your own review"\n'
        "}\n"
        "```\n"
    )


def _reextraction_timeout(explicit: "int | None" = None) -> int:
    """The second extraction's deadline (default 120 seconds).

    Same resolution contract as ``_seat_timeout``: an explicit caller value wins outright
    (floored at 1), else the default.
    """
    if explicit is not None:
        return max(1, int(explicit))
    return DEFAULT_REEXTRACTION_TIMEOUT_SECONDS


def _strip_trailing_commas(text: str) -> str:
    """Remove a trailing comma immediately before a closing ``}``/``]`` (a recurring
    codex/glm flake: ``{"a": 1,}``)."""
    return re.sub(r",(\s*[}\]])", r"\1", text)


def _extract_braced_object(text: str) -> Optional[str]:
    """Slice from the first ``{`` to the last ``}`` in ``text``.

    Strips prose bleed around the object (a panelist prefacing/trailing the JSON with
    commentary) and, as a side effect, strips a nested ` ```json ` code fence wrapped around
    the object too — the fence markers fall outside the first-``{``/last-``}`` window.
    """
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    return text[start:end + 1]


def _parse_json_loose(body: str) -> Optional[Any]:
    """Best-effort repair of a near-miss verdict JSON body before giving up.

    Tries, in order: the body as-is; the body with a braced-object extraction (drops prose
    bleed and any nested ```json fence); each of those with trailing commas stripped. Returns
    the parsed value, or ``None`` if nothing repairs into valid JSON.
    """
    candidates = [body.strip()]
    braced = _extract_braced_object(body)
    if braced is not None:
        candidates.append(braced)
    candidates.extend([_strip_trailing_commas(c) for c in list(candidates)])
    for candidate in candidates:
        try:
            return json.loads(candidate)
        except (json.JSONDecodeError, ValueError):
            continue
    return None


def _iter_fence_bodies(report_text: str) -> List[str]:
    """Return the body text of every ``vnx-plan-verdict`` fence, in document order.

    Each fence's body is bounded by the START of the NEXT ``_OPEN_FENCE`` occurrence
    (or end-of-text for the last fence) before the closing-``` search runs — so when a
    report contains more than one fence, an earlier fence's body slice can never bleed
    into a later fence (a naive ``rfind`` bound at end-of-text would pick up the LAST
    fence's closing marker for every earlier fence too).
    """
    opens: List[int] = []
    search_from = 0
    while True:
        idx = report_text.find(_OPEN_FENCE, search_from)
        if idx == -1:
            break
        opens.append(idx)
        search_from = idx + len(_OPEN_FENCE)
    bodies = []
    for i, idx in enumerate(opens):
        bound = opens[i + 1] if i + 1 < len(opens) else len(report_text)
        chunk = report_text[idx + len(_OPEN_FENCE):bound]
        close_idx = chunk.rfind("```")
        if close_idx != -1:
            chunk = chunk[:close_idx]
        bodies.append(chunk)
    return bodies


def parse_verdict(report_text: str) -> Dict[str, Any]:
    """Extract a ``vnx-plan-verdict`` block from a panelist report.

    Scans every ``vnx-plan-verdict`` fence from LAST to FIRST and returns the first one
    that parses into a valid verdict object. This matters when a panelist's final fence
    is the ECHOED verdict-contract EXAMPLE (containing the non-JSON union
    ``"verdict": "pass" | "revise" | "block"``) rather than its actual verdict: that
    fence is unparseable by construction, so without scanning backward past it a real
    verdict emitted earlier in the report would be lost to a spurious abstain.

    Tolerant of common near-miss formatting via ``_parse_json_loose`` — a trailing comma, prose
    bleeding in around the JSON object, or a nested ` ```json ` code fence wrapping the object —
    so a slightly-malformed body no longer forces a spurious abstain (the codex/glm verdict-JSON
    flake). The exact ``vnx-plan-verdict`` fence label is still required verbatim for EVERY
    candidate fence: that is the same marker ``_sanitize_doc`` neutralizes in untrusted plan-doc
    input, so this deliberately never falls back to a bare/relabeled ```json fence — doing so
    would reopen the verdict-spoofing hole (kimi finding 4) via a doc that gets echoed into a
    panelist's own report.

    Fail-safe by design: if NO fence parses into a valid verdict, the result is ``revise`` with
    ``parse_error=True`` so a missing/garbled verdict can never silently PASS.

    OI-1434 — the result also carries a ``seat_status`` naming WHICH failure this was, because
    ``parse_error`` alone folded three unlike outcomes into one word:

      - ``no_report``        — the lane returned an empty body. Nothing was reviewed.
      - ``prose_no_fence``   — real content, zero verdict fences. The plan WAS reviewed; only
                               the machine-readable block is missing. This is the status
                               ``run_panel`` re-extracts from (``_reextract_verdict``) before
                               it pays for a full re-dispatch.
      - ``unparseable_fence``— a fence exists but no body parses into a valid verdict. The
                               tolerant repair pass above already ran and still failed, so a
                               re-extraction of the same text buys nothing; the seat falls
                               through to the retry.
      - ``scored``           — a readable verdict.

    The three failure rationales are unchanged verbatim; the status is the machine-readable
    half of the same statement.
    """
    empty = {"verdict": "revise", "blocking_findings": [], "rationale": "", "parse_error": True}
    if not report_text:
        return {**empty, "rationale": "empty report", "seat_status": SEAT_NO_REPORT}
    bodies = _iter_fence_bodies(report_text)
    if not bodies:
        return {
            **empty, "rationale": "no verdict block found",
            "seat_status": SEAT_PROSE_NO_FENCE,
        }

    last_reason = "verdict block is not valid JSON"
    for body in reversed(bodies):
        data = _parse_json_loose(body)
        if data is None:
            last_reason = "verdict block is not valid JSON"
            continue
        if not isinstance(data, dict):
            last_reason = "verdict block is not a JSON object"
            continue
        verdict = str(data.get("verdict", "")).strip().lower()
        if verdict not in _VALID_VERDICTS:
            last_reason = f"unknown verdict {verdict!r}"
            continue
        findings = data.get("blocking_findings") or []
        if not isinstance(findings, list):
            findings = [str(findings)]
        return {
            "verdict": verdict,
            "blocking_findings": [str(x) for x in findings],
            "rationale": str(data.get("rationale", "")),
            "parse_error": False,
            "seat_status": SEAT_SCORED,
        }
    return {**empty, "rationale": last_reason, "seat_status": SEAT_UNPARSEABLE_FENCE}


@dataclass
class PanelistResult:
    label: str
    provider: str
    model: str = ""                  # the model_arg the panelist was dispatched with
    verdict: str = "revise"          # pass | revise | block
    blocking_findings: List[str] = field(default_factory=list)
    rationale: str = ""
    report_path: str = ""
    dispatched: bool = False         # did the dispatch + report read succeed
    parse_error: bool = False
    # OI-1066: the lane never produced a verdict at all because it never delivered
    # — a timeout, a governance-synthesized report, or no report file. This is a
    # THIRD category, distinct from ``parse_error`` (a REAL report whose verdict
    # fence wouldn't parse) and from ``not dispatched`` (the dispatch call itself
    # raised). A no-verdict seat MUST NOT be folded into "abstained" with a
    # parse_error seat: "abstained" reads as "the lane declined to weigh in",
    # but a timed-out lane never SAW the plan. The panel must not certify a PASS
    # on the remaining seats' strength when one seat has no verdict (see
    # apply_panel_rule).
    no_verdict: bool = False
    error: str = ""
    raw_text: str = ""               # OI-839: the lane's raw report, kept ONLY on
                                     # parse_error so the unparseable output survives
                                     # for diagnosis instead of vanishing with the tempfile
    # OI-1434: the named reason this seat did or did not score — one of
    # SEAT_STATUSES. Every production path sets it (``_dispatch_one`` /
    # ``_reextract_verdict``). It stays "" for a result built by hand without one
    # (the effectiveness probe, older tests): an
    # empty status means "not classified", never a status of its own, and the
    # rationale then names the seat without a status suffix rather than guessing
    # which flavor of unreadable it was.
    seat_status: str = ""
    # The dispatch id of the second extraction, when one ran. Non-empty ONLY when
    # a re-extraction was attempted — its presence is the seat's provenance trail
    # from the resolved verdict back to the governed dispatch that produced it.
    reextraction_dispatch_id: str = ""
    # R6 (OI-2039): why the run's final answer was refused — the run did not end
    # normally, or its archive is not bound to this dispatch. Non-empty ONLY then.
    # A seat R6 refused keeps its booking and is never re-extracted: the second
    # extraction would hand a failed run a verdict R6 refused it.
    final_answer_refused: str = ""


def is_scoring(result: "PanelistResult") -> bool:
    """True when this seat's verdict counts toward the panel arithmetic.

    One definition, used by the rule, the retry loop, and the seat ledger, so
    "scoring" can never mean three slightly different things in three places.
    A seat with an explicit ``seat_status`` is judged by that status alone
    (``SCORING_SEAT_STATUSES``); a result built without one falls back to the
    original three flags.
    """
    if result.seat_status:
        return result.seat_status in SCORING_SEAT_STATUSES
    return result.dispatched and not result.parse_error and not result.no_verdict


def _labelled(results: List["PanelistResult"]) -> str:
    """``label (seat_status)`` per seat, comma-joined — the naming the rationale uses.

    A seat with no recorded status renders as the bare label, so the rationale
    never invents a status it does not have (and the pre-OI-1434 rationale text
    stays a prefix of the new one).
    """
    return ", ".join(
        f"{r.label} ({r.seat_status})" if r.seat_status else r.label for r in results
    )


def count_scoring_seats(panelists: List[Dict[str, Any]]) -> int:
    """How many seats in a ``run_panel`` result actually scored.

    Takes the ``panelists`` list in its ``PanelistResult.__dict__`` form (what
    ``run_panel`` returns and ``planning_cli`` holds) and counts the seats whose
    ``seat_status`` is in ``SCORING_SEAT_STATUSES``. This is the number
    ``plan_gate_tiebreaker.record_round`` persists as ``scored_seats``, so the
    gate can tell a round that was READ from a round that merely RAN
    (OI-1280). A seat dict without a status falls back to the three flags, the
    same way ``is_scoring`` does.
    """
    return sum(1 for p in panelists if _panelist_scores(p))


def _panelist_scores(panelist: Dict[str, Any]) -> bool:
    """``is_scoring`` for a seat in its ``PanelistResult.__dict__`` form."""
    status = str(panelist.get("seat_status") or "")
    if status:
        return status in SCORING_SEAT_STATUSES
    return bool(
        panelist.get("dispatched")
        and not panelist.get("parse_error")
        and not panelist.get("no_verdict")
    )


def seat_verdicts_of(panelists: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Each seat's verdict on the plan it read, in the form a round record keeps (P2).

    Takes ``run_panel``'s ``panelists`` list. ``verdict`` is the seat's own verdict
    when it scored, ``no-verdict`` when its lane never delivered and ``abstain``
    otherwise: the words the seat ledger uses. The round record carries this so a
    later run on the same plan version sees a BLOCK without running the seat again.
    """
    verdicts: List[Dict[str, Any]] = []
    for p in panelists:
        if _panelist_scores(p):
            verdict = str(p.get("verdict") or "")
        else:
            verdict = "no-verdict" if p.get("no_verdict") else "abstain"
        verdicts.append({
            "seat": str(p.get("label") or ""),
            "verdict": verdict,
            "findings": [str(f) for f in p.get("blocking_findings") or []],
            "rationale": str(p.get("rationale") or ""),
        })
    return verdicts


def _decision(decision: str, block: int, revise: int, passes: int, rationale: str) -> Dict[str, Any]:
    return {
        "decision": decision,
        "block_count": block,
        "revise_count": revise,
        "pass_count": passes,
        "rationale": rationale,
    }


def apply_panel_rule(
    results: List[PanelistResult], *, quorum: Optional[int] = None,
) -> Dict[str, Any]:
    """The PM-SKILL pass/fail rule, with NON-SCORING lanes + a liveness quorum.

    A lane with no readable verdict (undispatched, or a report whose verdict block did not
    parse) is NON-SCORING: it ABSTAINS rather than vetoing. Rationale (2026-06-24): a
    structurally-broken or input-degraded lane (e.g. a model that won't emit the requested
    fence on a large doc) must not veto a substantive PASS from the readable lanes forever —
    that is a liveness hole, not safety. The non-scoring lanes are named in the rationale so
    the abstention is transparent, never silent.

    OI-1066: a lane that never produced a verdict AT ALL because it never delivered
    (``PanelistResult.no_verdict`` — a timeout, a governance-synthesized report, or no
    report file) is a THIRD category, NOT folded into the abstaining parse_error lanes.
    "Abstained" reads as "the lane declined to weigh in"; a no-verdict lane never SAW the
    plan. For an operator judging whether a PASS means anything that is the whole
    difference, so the rule is:

        PASS requires that NO seat is in the no-verdict category.

    A panel with any no-verdict seat cannot certify a PASS on the remaining seats'
    strength alone — it returns REVISE (or INFRA_FAIL when every seat is no-verdict /
    there are zero readable verdicts, so an all-seats-down panel stays an infrastructure
    outcome and never a content verdict). The reasoning is asymmetric to the
    2026-06-24 abstain rule on purpose: a model that ANSWERED but malformed its verdict
    still SAW the plan, so it may legitimately abstain; a lane that timed out did not,
    so its silence is not an abstention. The no-verdict seats are named in the rationale
    under their own label (``no-verdict (timeout/no-report)``) so the one-line summary
    distinguishes them from the abstained seats.

    OI-1434: every named lane in the rationale carries its ``seat_status`` in parentheses
    — ``glm-5.2-harness (prose_no_fence)`` reads differently from
    ``glm-5.2-harness (no_report)``, and an operator reading "below quorum" can now see
    whether the missing voices reviewed the plan and mis-formatted, or never delivered at
    all. The category a seat lands in is unchanged; only its silence now has a name.

    Over the SCORING (readable) lanes only:
    - infra floor: ZERO readable verdicts is NOT a plan judgment — the plan was never
      reviewed. That returns INFRA_FAIL (an infrastructure outcome, distinct from every
      content verdict) so a fleet-wide lane breakage can never read as an inhoudelijk
      REVISE ("revise the plan") for a plan no lane ever saw.
    - quorum: the readable verdicts a PASS needs. ``quorum`` when the caller passes one
      (P2: the default composition passes 1, so one readable PASS certifies even when a
      BLOCK brought the escalation seat in), else ``panel_floor(len(results))``: a
      multi-seat panel keeps two voices, a deliberate one-seat panel needs its one.
    - any BLOCK -> REVISE.
    - >= 2 REVISE -> REVISE.
    - <= 1 REVISE and no BLOCK, with passes OUTnumbering the dissent -> PASS (the lone dissent
      folds as a tracked note); a tie is safety-first REVISE.
    - any no-verdict seat -> PASS is forbidden (REVISE, or INFRA_FAIL at zero readable).
    """
    if not results:
        # An empty panel must never fall through to PASS (misconfigured panel=[]).
        return _decision("REVISE", 0, 0, 0, "no panelists ran — empty panel, cannot certify")
    # OI-1066: three categories, not two.
    #   scoring    — dispatched, no parse error, NOT no-verdict (the verdicts that count)
    #   no_verdict — the lane never delivered a verdict at all (timeout/synthesized/no file)
    #   abstained  — a real report whose fence would not parse (the 2026-06-24 non-scoring lane)
    scoring = [r for r in results if is_scoring(r)]
    no_verdict = [r for r in results if r.no_verdict]
    abstained = [r for r in results if not is_scoring(r) and not r.no_verdict]
    nv_note = (
        f"; no-verdict (timeout/no-report): {_labelled(no_verdict)}"
        if no_verdict else ""
    )
    ns_note = (
        f"; non-scoring (abstained): {_labelled(abstained)}"
        if abstained else ""
    )
    block = sum(1 for r in scoring if r.verdict == "block")
    revise = sum(1 for r in scoring if r.verdict == "revise")
    passes = sum(1 for r in scoring if r.verdict == "pass")

    if not scoring:
        # 0 of N readable: every lane failed to dispatch, produced an unreadable verdict, or
        # never delivered at all. The plan was NOT reviewed — this is an infrastructure
        # failure, not a plan verdict, and must never read as "revise the plan and re-run".
        return _decision(
            "INFRA_FAIL", block, revise, passes,
            f"0 readable verdicts of {len(results)} — no lane produced a verdict, so "
            "the plan was NOT reviewed. This is an infrastructure failure, not a plan "
            "judgment: fix the lanes and re-run the gate"
            f"{ns_note}{nv_note}",
        )

    # OI-1066: a panel where any seat produced NO verdict at all cannot certify a PASS
    # on the strength of the remaining seats alone. This is REVISE (not INFRA_FAIL): at
    # least one lane DID review the plan, so there is a plan judgment to hand back — but
    # it cannot be a clean PASS while a seat that should have weighed in never saw the
    # plan. An operator must re-run so every seat gets the plan.
    if no_verdict:
        return _decision(
            "REVISE", block, revise, passes,
            f"{len(no_verdict)} seat(s) produced no verdict (timeout/no-report) of "
            f"{len(results)} — a lane that never saw the plan cannot be folded into a "
            f"PASS; re-run the gate so every seat delivers"
            f"{ns_note}{nv_note}",
        )

    # Liveness quorum: a multi-member panel must keep >= 2 readable voices to certify, so a
    # degraded 3-panel with only one readable lane can't pass on a single voice. A DELIBERATE
    # 1-member panel needs only its one voice. The caller's composition decides when it
    # knows better than the result count (P2's default seat plus its escalation seat).
    required = quorum if quorum is not None else panel_floor(len(results))
    if len(scoring) < required:
        return _decision(
            "REVISE", block, revise, passes,
            f"only {len(scoring)} readable verdict(s) of {len(results)} — below quorum "
            f"({required}); cannot certify{ns_note}{nv_note}",
        )
    if block >= 1:
        return _decision(
            "REVISE", block, revise, passes,
            f"{block} BLOCK verdict(s) — revise the blocking sections, re-run the delta only{ns_note}{nv_note}",
        )
    if revise >= 2:
        return _decision(
            "REVISE", block, revise, passes,
            f"{revise} REVISE verdicts — one revise round{ns_note}{nv_note}",
        )
    if passes > revise:
        dissent = [r.label for r in scoring if r.verdict != "pass"]
        note = f"folded dissent (tracked): {', '.join(dissent)}" if dissent else "unanimous pass (scoring)"
        return _decision("PASS", block, revise, passes, note + ns_note + nv_note)
    return _decision(
        "REVISE", block, revise, passes,
        f"no passing majority — the dissent is not outnumbered{ns_note}{nv_note}",
    )


def _resolve_data_dir(data_dir: Optional[str]) -> Path:
    """Resolve the data_dir the panel reports are written under and read back from.

    Resolution order (matches the rest of the fabric):
      1. A caller-supplied ``data_dir`` wins.
      2. ``VNX_DATA_DIR`` — honored on the NORMAL path, and ONLY when
         ``VNX_DATA_DIR_EXPLICIT=1`` is also set (the same two-key contract as
         ``project_root.resolve_data_dir`` / ``vnx_paths.resolve_paths``). A bare
         inherited ``VNX_DATA_DIR`` is pollution, not config: it is ignored with a
         warning, never silently honored.
      3. The central store for the ACTIVE project: ``~/.vnx-data/<project_id>`` via
         ``project_root.resolve_project_id()`` (env > ``.vnx-project-id`` marker >
         git remote) + ``project_root.resolve_central_data_dir()`` — the same store
         ``provider_dispatch._resolve_data_dir`` writes the provider-lane reports to,
         so the write path and ``_read_report``'s read-back base always agree.

    The data dir must NEVER be derived from this module's own location: in a central
    install ``__file__`` sits inside the read-only ``~/.vnx-system/versions/<v>/``
    tree, so ``resolve_data_dir(caller_file=__file__)`` resolves the keystone and
    every report write dies with EACCES (fleet-wide plan-gate block, 2026-07-31 —
    latent since the lane existed; surfaced when pinned version dirs went read-only).

    There is deliberately NO tempfile fallback: a gate report that must be read back
    from a throwaway dir is a silent verdict loss, not a degradation. When no
    project_id can be resolved this raises — loudly — instead of writing state the
    gate will never find.

    A ``None`` base means ``_read_report``'s base-fallback path can never resolve the
    claude seat's report: unlike ``provider_dispatch``, the headless lane prints no
    ``Report:`` stderr line, so the opus seat's authored report is never found ->
    NO-VERDICT rc=1 "staging_validator: unstaged dispatch override" (#1102 class bug).
    """
    if data_dir:
        return Path(data_dir)
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))

    explicit_val = os.environ.get("VNX_DATA_DIR", "").strip()
    if explicit_val:
        if os.environ.get("VNX_DATA_DIR_EXPLICIT") == "1":
            return Path(explicit_val).expanduser().resolve()
        warnings.warn(
            f"VNX_DATA_DIR env-var set ({explicit_val}) but VNX_DATA_DIR_EXPLICIT=1 "
            "is required for it to be honored. Ignoring and resolving the central "
            "store for the active project_id instead. "
            "See https://github.com/Vinix24/vnx-orchestration/issues/225",
            DeprecationWarning,
            stacklevel=2,
        )

    from project_root import resolve_central_data_dir, resolve_project_id  # noqa: PLC0415
    try:
        project_id = resolve_project_id()
    except Exception as exc:
        raise RuntimeError(
            "plan-gate panel: cannot resolve the active project_id, so there is no "
            "central store to write panel reports to. Set VNX_PROJECT_ID, run from a "
            "project with a .vnx-project-id marker, or pass data_dir explicitly. "
            "(No tempfile fallback: a gate report written to a throwaway dir is a "
            "silently lost verdict.)"
        ) from exc
    return resolve_central_data_dir(project_id)


def _seat_checkout() -> Path:
    """The checkout a claude seat runs ``claude -p`` in.

    A plan review READS: the plan from the temp file the instruction names, and the
    repository it is reviewing against (git log/diff/show, grep — the whole bash
    allow-list of the plan-reviewer profile). It WRITES exactly one file, the verdict
    report, at an absolute path the instruction names. So the seat runs in the SHARED
    checkout: no ``git worktree add`` per seat (on a large repo that cost more than the
    review itself and timed the seat out), and the review is grounded against the real
    tree instead of a copy of it.

    Resolved from the INVOCATION context, never from this module's own location: in a
    central install the panel code sits under ``~/.vnx-system/versions/<v>/``, and a seat
    spawned there would review the keystone instead of the operator's project — the same
    trap ``_resolve_data_dir`` documents for the data dir.
    """
    env_root = os.environ.get("VNX_PROJECT_ROOT", "").strip()
    if env_root and Path(env_root).is_dir():
        return Path(env_root).resolve()
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    from project_root import resolve_project_root  # noqa: PLC0415
    return resolve_project_root()


def _seat_lane_outcome(result: Any) -> str:
    """One line naming what the lane did, stamped on the seat's synthesized receipt.

    ``dispatch_govern.ensure_receipt`` writes this into ``failure_reason``. The tmux
    lane's default there was a fixed literal ("tmux_receipt_deadline_exceeded") that
    claimed a deadline for every outcome including success; the headless lane holds the
    adapter result in-process, so the receipt can carry what actually happened.
    """
    if result.status == "success":
        return "claude_headless_completed"
    if result.status == "timeout":
        return f"claude_headless_deadline_exceeded (rc={result.returncode})"
    return (
        f"claude_headless_{result.status} (rc={result.returncode}): "
        f"{result.error or 'no error text from the lane'}"
    )


@contextmanager
def _seat_env_pins(base: Path) -> Iterator[None]:
    """The claude seat's env pins on ``os.environ`` for one run, restored exactly afterwards.

    Why on ``os.environ`` and not a child-only mapping: see
    ``_run_claude_headless_seat``. A key that did not exist before the run does
    not exist after it.
    """
    pins = {
        "VNX_DATA_DIR": str(base),
        "VNX_DATA_DIR_EXPLICIT": "1",
        "VNX_WORKER_SCOPED": "1",
    }
    restore = {key: os.environ.get(key) for key in pins}
    try:
        os.environ.update(pins)
        yield
    finally:
        for key, previous in restore.items():
            if previous is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = previous


def _archive_seat_stream(base: Path, dispatch_id: str) -> Optional[Path]:
    """Archive a claude seat's completed event stream when its run ends (R6, OI-2039).

    The seat's adapter writes ``<base>/events/plan-gate/<dispatch_id>.ndjson``
    (its EventStore resolves the data dir while the pins are on; the stream is
    the run's own, OI-2115), and neither the adapter nor ``dispatch_govern``
    archives it. Before R6 the archive came into being only when the next
    dispatch on the terminal rotated the boundary, seconds after
    ``_seat_final_answer`` had looked for it, so a claude seat's final answer
    was never read. This is the teardown provider_dispatch and the
    door's headless envelope already run, done for the seat's own events dir
    (an explicit path, not the ambient env the pins were just taken off).

    A stream that holds another dispatch's event is left alone
    (``EventStore.archive_completed_stream``); the seat then reads as it did
    before: no archive, so the re-extraction runs.
    """
    return event_store.EventStore(events_dir=Path(base) / "events").archive_completed_stream(
        _PANEL_TERMINAL_ID, dispatch_id,
    )


def _content_checked_checkout(dispatch_id: str, model: str, instruction: str, base: Path, scratch: Path) -> Path:
    """The seat's checkout, after the content check on who really gets the prompt (ADR-117): Claude, or the host of a redirect.

    The instruction only names the plan, so the files in *scratch* are judged with it. A refusal carries ``REJECT_CODE``, as
    that of a ``provider_dispatch`` child does: the seat is not run again and no other outside provider takes it over."""
    from dispatch_envelope import _prompt_receiver  # noqa: PLC0415
    checkout, receiver = _seat_checkout(), _prompt_receiver("claude-subprocess", model)
    if review_content_check.is_inside(receiver):
        return checkout
    try:
        text = "\n".join([instruction, *(p.read_text(encoding="utf-8") for p in sorted(scratch.iterdir()) if p.is_file())])
    except (OSError, ValueError):
        text = None  # refuses: what cannot be read cannot be judged
    try:
        review_content_check.require(receiver, text, state_dir=base / "state", project_root=checkout, start_id=dispatch_id)
    except review_content_check.ContentRefused as refused:
        raise RuntimeError(f"{review_content_check.REJECT_CODE}: {refused}") from refused
    return checkout


def _close_seat_tmp(dispatch_id: str, base: Path, checkout: Path) -> None:
    """Remove the seat's dispatch TMPDIR: after govern (SV-4b), or after the reap of a child (OI-3796).

    Under the pins of the run, so the key and the project resolve as they did for the spawn that made
    the directory. ``close_dispatch_tmp`` logs a refusal or a failure and never raises: it cannot
    change the outcome of the seat. A *checkout* that is itself a worktree has its process record in
    the main checkout, where the spawn wrote it.
    """
    import worktree_location  # noqa: PLC0415
    root = worktree_location.repo_root_of_worktree(checkout) or checkout
    with _seat_env_pins(base):
        worktree_location.close_dispatch_tmp(dispatch_id, base / "state", repo_root=root)


def _run_claude_headless_seat(
    *,
    dispatch_id: str,
    model: str,
    instruction: str,
    role: str,
    base: Path,
    timeout_seconds: int,
    scratch: Path,
) -> str:
    """Run ONE claude seat on the headless lane and return its report text.

    Reuses the door's building blocks rather than growing a second ``claude -p``
    wrapper: ``ClaudeSubprocessAdapter`` is the same adapter
    ``dispatch_envelope.run_envelope_headless_plan`` runs the door's headless dispatches
    through, and ``dispatch_govern.govern`` is the same GOVERN step the lanes share.
    What this does NOT reuse is the envelope around them — a permit-carrying
    ExecutionPlan, an isolated worktree, and push+PR enforcement are the shape of a
    dispatch that DELIVERS code, and a plan review delivers a verdict file.

    The env pins are set on ``os.environ`` for the duration of the run, not passed as a
    child-only mapping, because they have to bind in BOTH directions:
      - the child inherits them (``SubprocessAdapter.deliver`` builds the worker env
        from ``os.environ.copy()``), which is what OI-1153 asks for — the seat's report
        write path and ``_read_report``'s read-back base stay one directory;
      - ``VNX_WORKER_SCOPED=1`` is read HERE, in this process, while
        ``subprocess_adapter._build_worker_scope_args`` builds the argv. Without it the
        seat spawns with blanket ``--dangerously-skip-permissions`` instead of the
        plan-reviewer profile's read-only tool scope, which in a shared checkout is the
        difference between a reviewer and a writer.
    They are restored afterwards, so a seat never leaves a process-wide side effect
    behind for the next seat or for the caller.

    GOVERN always runs, exactly as the door's lanes do: the seat's report and receipt do
    not become optional because the worker went quiet. That is also what keeps the panel's
    three-way seat classification honest — when the worker authors nothing, govern writes
    the body carrying ``SYNTHESIZED_REPORT_MARKER`` and the seat reads back as
    ``no_verdict`` ("the lane never delivered") instead of as an abstention.

    The seat runs in the Claude Code sandbox (ADR-100) with *scratch* as its only write
    boundary: it writes its report there, and the lane copies it into ``unified_reports/``
    (outside the sandbox, never over an existing file) before govern runs. A host that cannot
    sandbox fails the seat as ``lane_unsandboxed``; there is no unsandboxed fallback.

    Raises RuntimeError when not even govern left a readable report — the seat then books
    ``dispatched=False`` and the message carries the lane's own failure reason.
    """
    from envelope_adapters_claude import ClaudeSubprocessAdapter  # noqa: PLC0415
    from envelope_types import EnvelopeSpec  # noqa: PLC0415

    checkout = _content_checked_checkout(dispatch_id, model, instruction, base, scratch)
    spec = EnvelopeSpec(
        dispatch_id=dispatch_id,
        terminal_id=_PANEL_TERMINAL_ID,
        provider="claude",
        model=model,
        instruction=instruction,
        role=role,
        pr_id=None,
        state_dir=base / "state",
        data_dir=base,
        deadline_seconds=timeout_seconds,
        # OI-1422: a seat is a read-only verdict worker, never a delivery worker.
        # Same task_class the provider branch stamps, for the same reason — it is the
        # fabric's canonical class for reviewer work and a member of
        # phantom_guard.REVIEW_TASK_CLASSES.
        task_class="research_structured",
    )

    start = datetime.now(timezone.utc)
    with _seat_env_pins(base):
        result = ClaudeSubprocessAdapter().run(spec, cwd=checkout, sandbox_allow_write=[scratch])
    duration = (datetime.now(timezone.utc) - start).total_seconds()
    from lane_publication import collect_report
    collect_report(dispatch_id=dispatch_id, wt_path=scratch, data_dir=base, src_parts=(), suffixes=(".md",))
    _archive_seat_stream(base, dispatch_id)

    from dispatch_govern import GovernRaw, GovernSpec, govern  # noqa: PLC0415
    govern(
        GovernSpec(
            dispatch_id=dispatch_id,
            terminal_id=_PANEL_TERMINAL_ID,
            instruction=instruction,
            data_dir=base,
            state_dir=base / "state",
            worktree_path=checkout,
            model=model,
            role=role,
            task_class=spec.task_class,
        ),
        # receipt=None is what arms ensure_receipt's fallback: a seat worker writes a
        # report, never its own receipt, so without this the seat's run would leave no
        # ledger row at all.
        GovernRaw(
            receipt=None,
            duration_seconds=duration,
            failure_reason=_seat_lane_outcome(result),
        ),
        lane=_HEADLESS_LANE,
    )
    _close_seat_tmp(dispatch_id, base, checkout)  # not reached when govern raises: the directory then stays
    report = _read_report(base, dispatch_id, "")
    if report is None:
        raise RuntimeError(
            f"no report for {dispatch_id} (rc={result.returncode} "
            f"status={result.status}): {result.error or 'no error text from the lane'} "
            f"| completion: {(result.completion_text or '')[-400:]}"
        )
    return report


def _seat_child_env(base: Path, total_deadline_seconds: Optional[int]) -> Dict[str, str]:
    """The environment ``_make_default_dispatcher`` hands a provider_dispatch child.

    A copy of this process's environment — never ``os.environ`` itself — with the
    data dir pinned (OI-1153, see the call site) and, when a caller passes one, the
    lane's own deadline as ``VNX_TOTAL_DEADLINE`` (OI-2066). Without a deadline the
    result is exactly the env the dispatcher built before OI-2066.
    """
    env = dict(os.environ)
    from envelope_adapters_claude import PYTEST_TEMPROOT_ENV  # noqa: PLC0415
    env.pop(PYTEST_TEMPROOT_ENV, None)  # SV-7: no TMPDIR set here; the child sets both for its own dispatch
    env["VNX_DATA_DIR"] = str(base)
    env["VNX_DATA_DIR_EXPLICIT"] = "1"
    if total_deadline_seconds is not None:
        env["VNX_TOTAL_DEADLINE"] = str(total_deadline_seconds)
    return env


def _run_provider_lane_child(
    cmd: List[str],
    *,
    env: Dict[str, str],
    timeout_seconds: int,
    dispatch_id: str,
    data_dir: Path,
) -> subprocess.CompletedProcess:
    """Run the ``provider_dispatch.py`` child and reap its worktree if it dies.

    The child creates its own isolated worktree and removes it in its own
    ``finally``.  A child killed for exceeding *timeout_seconds* (SIGKILL from
    ``subprocess.run``) never reaches that ``finally``, so the parent reaps the
    tree here — otherwise every timed-out gate seat leaks a
    ``dispatch-*-gate-*`` worktree under ``.vnx-data/worktrees/`` (measured
    2026-10-24: 11 such trees).  The reap never alters the outcome: a
    ``TimeoutExpired`` still propagates to the caller after it.

    The reap is narrowed to a tree this child run could have created
    (``reap_child_worktree_on_exit``): whether the path exists is recorded
    BEFORE ``subprocess.run``, and a tree that existed before is never reaped.
    A tree that appeared during the run is reaped only while the parent holds
    its occupancy lock exclusively, so a duplicate seat that exited on
    ``WorktreeOccupied`` never tears down its live sibling's tree.

    *data_dir* is the dispatcher's resolved ``base`` — the ``VNX_DATA_DIR``
    pinned into *env* — so the reap reads the claim registry the child wrote,
    not one this process would resolve from its own environment.  The teardown
    event is filed under ``_PARENT_REAP_TERMINAL_ID``.

    ``review_only=True`` is correct for every seat this dispatcher builds: they
    run with ``--no-auto-commit`` and materialize only a disposable PR
    reproduction, which ``remove_dispatch_worktree`` discards before
    classification — and only while HEAD still equals the recorded base, so a
    real local commit's branch is never discarded.  The claude branch never
    reaches this helper.
    """
    with dispatch_worktree_isolation.reap_child_worktree_on_exit(
        dispatch_id, data_dir=data_dir, terminal_id=_PARENT_REAP_TERMINAL_ID,
        review_only=True,
        # OI-3796: a killed child removed no TMPDIR. Closed from here because the
        # child's env pins (_close_seat_tmp) are not set inside the reap.
        on_reaped=lambda root: _close_seat_tmp(dispatch_id, data_dir, root),
    ):
        return subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout_seconds,
            check=False, env=env,
        )


PANEL_RETRY_COUNT = 1


def _panel_retry_count() -> int:
    """Extra attempts for a flaked panelist (a fixed 1).

    A panelist whose verdict is unparseable (parse_error) or that failed to dispatch is a
    transient-flake suspect (the codex verdict-JSON flake, the glm parse flake). It is retried
    up to this many times before it falls through to the abstain/non-scoring path — recovering
    the flake without letting one down lane force a REVISE.
    """
    return PANEL_RETRY_COUNT


# The per-seat deadline default. Before OI-1068 this was a bare literal (900) baked into
# run_panel's signature with no override knob, so a seat that could not meet a 900s deadline
# booked a fabricated abstention with no way to widen it — on mission-control the opus lane
# hit three consecutive timeouts in one afternoon. The deadline is now the CLI flag
# (``--seat-timeout``) or this constant; run_panel resolves to this when the caller does
# not pass an explicit timeout.
DEFAULT_SEAT_TIMEOUT_SECONDS = 900


def _seat_timeout(explicit: "int | None" = None) -> int:
    """Resolve a panelist's per-seat deadline (default 900 seconds).

    A caller that already resolved a value — the CLI flag ``--seat-timeout`` — passes it as
    ``explicit`` and it wins outright (None means "no explicit value, use the default").
    Returned value is always a positive int (>= 1).
    """
    if explicit is not None:
        return max(1, int(explicit))
    return DEFAULT_SEAT_TIMEOUT_SECONDS


# The two parse outcomes in which a report carries no verdict fence at all (R6). A
# report whose fence exists but will not parse is the model's own written block, and
# its booking (unparseable_fence) stands: the final answer never overrides it.
_NO_FENCE_STATUSES = frozenset({SEAT_NO_REPORT, SEAT_PROSE_NO_FENCE})


def _readable_plan_verdict(text: str) -> Optional[Dict[str, Any]]:
    """``parse_verdict`` of *text* when it reads a verdict, else None (R6's parser for a seat)."""
    parsed = parse_verdict(text)
    return None if parsed["parse_error"] else parsed


def _seat_final_answer(
    archive_base: Optional[Path], dispatch_id: str, report_text: str, parsed: Dict[str, Any],
) -> Optional[final_answer_verdict.FinalAnswerVerdict]:
    """The verdict of a seat's final answer when its report carries no fence (R6, OI-2039).

    Read with ``parse_verdict``, the parser a seat's report goes through, so a
    plan seat never reads a PR-review verdict. ``archive_base`` is the data dir
    the panel's lanes write under; without one there is nothing to read. A
    synthesized or deadline-cut report never gets here: ``_dispatch_one`` books
    those as ``lane_no_answer`` first, and ``recover_verdict`` refuses them as
    well.
    """
    if archive_base is None or parsed["seat_status"] not in _NO_FENCE_STATUSES:
        return None
    return final_answer_verdict.recover_verdict(
        archive_base, dispatch_id, report_text=report_text, parse=_readable_plan_verdict,
    )


def _store_project_id(data_dir: Optional[str]) -> Optional[str]:
    """The tenant of the store this run writes into (ADR-007), through the one resolver.

    A data dir under ``.vnx-data/<project>/`` names its own tenant and that answer
    wins over the ambient ``VNX_PROJECT_ID``; an unnamed store with no marker
    returns None and its cost goes to the unattributed ledger (ADR-094).
    """
    import harness_run_cost  # sibling module

    return harness_run_cost.ledger_project_id(Path(data_dir) / "state" if data_dir else None)


def _seat_producer(member: Dict[str, str]) -> str:
    """The ledger producer naming this seat: ``plan_gate-<label>``.

    K3-1a's ``ref`` is log context only, so the seat's own name rides the
    producer — the shape ``panel_leg_cost.producer_for`` uses. A label is
    sanitised so it can never carry the ``:`` that splits a ``run_id``.
    """
    label = re.sub(r"[^A-Za-z0-9._-]", "_", str(member.get("label") or "seat"))
    return f"plan_gate-{label}"


def _book_seat_attempt(
    member: Dict[str, str],
    *,
    execution_id: str,
    dispatch_id: str,
    started: datetime,
    ended: datetime,
    error: Optional[BaseException],
    data_dir: Optional[str],
    project_id: Optional[str],
    report_text: str,
) -> None:
    """Book this seat dispatch as one cost-ledger line (K3-1b), or none with no store.

    A seat's run ends HERE, in the panel process: the dispatcher returns the
    report text (or raises), and nothing further down reports usage. The line's
    identity is the run's own ``execution_id``, minted before the call, and its
    provider/model come from what the panel launched (the registry-resolved
    lane model, ADR-036), never from a model named in the report.

    A raised dispatch is a door refusal when its text carries the door's code:
    that attempt provably never started and books zero; any other raised
    dispatch started and lost its answer, so it books unknown. Nothing here may
    fail the panel (a seat's verdict is not the ledger's to lose): best-effort,
    one WARNING. The tenant is the store's (ADR-007): ``project_id`` when the
    caller named one, else the project the data dir itself names.
    """
    if not data_dir:
        return
    try:
        import harness_run_cost  # sibling module
        import panel_leg_cost  # sibling module
        from provider_costs import costs_path_in

        provider = member["provider"]
        refusal = harness_run_cost.door_refusal_reason(error) if error is not None else None
        run = harness_run_cost.AttemptRun(
            provider=provider,
            model=harness_run_cost.lane_model(provider, member.get("model_arg", "")),
            execution_id=execution_id,
            started=started, ended=ended,
            outcome=(harness_run_cost.ATTEMPT_REFUSED if refusal else harness_run_cost.ATTEMPT_RAN),
            reason=refusal or ("seat_dispatch_error" if error is not None else ""),
            **{"token_usage": panel_leg_cost.harness_report_token_usage(
                report_text, provider=provider, dispatch_id=dispatch_id,
            )},
        )
        harness_run_cost.record_attempt_run(
            run,
            project_id=project_id or harness_run_cost.ledger_project_id(Path(data_dir) / "state"),
            producer=_seat_producer(member), ref=dispatch_id, role="plan_gate",
            ledger_path=costs_path_in(Path(data_dir)),
        )
    except Exception as exc:  # vnx-silent-except: a seat's cost line never fails the panel
        logger.warning(
            "plan_gate_panel: seat %s attempt %s not booked (%s): %s",
            member.get("label"), dispatch_id, type(exc).__name__, exc,
        )


def _dispatch_one(
    dispatcher: DispatcherFn, member: Dict[str, str], instruction: str, dispatch_id: str,
    archive_base: Optional[Path] = None, *,
    data_dir: Optional[str] = None, project_id: Optional[str] = None,
) -> PanelistResult:
    """Dispatch ONE panelist once and parse its verdict into a ``PanelistResult``.

    Best-effort and non-raising: a dispatch / report-read failure returns a non-scoring result
    (``dispatched=False``, ``error`` set); a returned report whose verdict block does not parse
    returns ``parse_error=True``. Both outcomes are RETRYABLE by ``run_panel`` before they fall
    through to the abstain path — a retry that itself errors just degrades to the same abstain.

    OI-1066: a returned report that carries the governance-synthesized marker
    (``SYNTHESIZED_REPORT_MARKER``) is a NO-VERDICT result — the lane RAN but the
    governance layer had to fabricate the report itself because the worker never
    authored one (a timeout, or no report file at all). This is a THIRD category,
    distinct from ``parse_error`` (a REAL report whose fence would not parse) and
    from a raised dispatch (``dispatched=False``): a synthesized seat saw the plan
    dispatched but never got a verdict back, so the seat must not be folded into
    "abstained" with a parse-flaked seat. A raised dispatch stays ``dispatched=False``
    (the 2026-06-24 undispatched-lane non-scoring behaviour), and ``parse_error``
    is left untouched for a real report whose fence would not parse (the 2026-06-24
    fail-safe stays exactly as-is). All three non-scoring flavors are retryable.

    R6 (OI-2039): a report with no verdict fence is not the end of it when
    ``archive_base`` is given. The run's final answer is read
    (``_seat_final_answer``); a readable verdict there books the seat
    ``scored_via_final_answer``. A run R6 refuses keeps its booking and carries
    the reason in ``final_answer_refused``.
    """
    if member.get("model_error"):
        return PanelistResult(
            label=member["label"], provider=member["provider"],
            model=member.get("model_arg", ""),
            dispatched=False, error=member["model_error"], report_path=dispatch_id,
            seat_status=SEAT_MODEL_UNRESOLVED,
        )
    # K3-1b: the run's identity is minted HERE, before the call, so a report read
    # again later (a re-parse, a re-render) can never book a second line.
    execution_id = gate_status.new_execution_id()
    started = datetime.now(timezone.utc)
    dispatch_exc: Optional[BaseException] = None
    report_text = ""
    try:
        report_text = dispatcher(member["provider"], member["model_arg"], instruction, dispatch_id)
    except Exception as exc:  # vnx-silent-except: dispatch/report-read failure -> no verdict, recorded as abstain
        dispatch_exc = exc
    # The dispatch ended (answered or raised), so its one line is booked before
    # the verdict is read and never changes it.
    _book_seat_attempt(
        member, execution_id=execution_id, dispatch_id=dispatch_id, started=started,
        ended=datetime.now(timezone.utc), error=dispatch_exc,
        data_dir=data_dir, project_id=project_id, report_text=report_text,
    )
    if dispatch_exc is not None:
        return PanelistResult(
            label=member["label"], provider=member["provider"],
            model=member.get("model_arg", ""),
            dispatched=False, error=str(dispatch_exc), report_path=dispatch_id,
            seat_status=SEAT_DISPATCH_FAILED,
        )
    # OI-1066: detect the synthesized marker BEFORE parse_verdict. A fabricated
    # body has no verdict fence, so parse_verdict would otherwise return its
    # parse_error fail-safe and the seat would read as "answered but malformed" —
    # the very conflation this fix separates. The marker is the writer's own
    # machine-readable stamp, so an exact substring match is both sufficient and
    # stable (prose wording drifts; the marker does not).
    # OI-2066: a report whose frontmatter says the lane's own deadline stopped
    # the run is the same no-verdict seat, whatever fence it happens to hold —
    # the review never finished, so a partial verdict block in it never scores.
    no_answer = (
        "synthesized report" if SYNTHESIZED_REPORT_MARKER in (report_text or "")
        else lane_deadline_detail(report_text)
    )
    if no_answer is not None:
        return PanelistResult(
            label=member["label"], provider=member["provider"],
            model=member.get("model_arg", ""),
            verdict="revise", rationale=f"lane produced no verdict ({no_answer})",
            dispatched=True, parse_error=False, no_verdict=True,
            report_path=dispatch_id,
            seat_status=SEAT_LANE_NO_ANSWER,
        )
    parsed = parse_verdict(report_text)
    final_answer = _seat_final_answer(archive_base, dispatch_id, report_text, parsed)
    if final_answer is not None and final_answer.recovered:
        parsed = {**final_answer.verdict, "seat_status": SEAT_SCORED_VIA_FINAL_ANSWER}
    # OI-839: on parse_error the raw lane output is the ONLY diagnostic that tells
    # us WHAT failed to parse (trailing comma, prose-bleed, nested fence). Keep it
    # on the result so _emit_seat_records can persist it into the hash-chained
    # seat ledger — previously it vanished with the temporary report file.
    return PanelistResult(
        label=member["label"], provider=member["provider"],
        model=member.get("model_arg", ""),
        verdict=parsed["verdict"], blocking_findings=parsed["blocking_findings"],
        rationale=parsed["rationale"], parse_error=parsed["parse_error"],
        dispatched=True, report_path=dispatch_id,
        raw_text=report_text if parsed["parse_error"] else "",
        seat_status=parsed["seat_status"],
        final_answer_refused=(
            final_answer.detail if final_answer is not None and final_answer.refused else ""
        ),
    )


def _reextract_verdict(
    dispatcher: DispatcherFn,
    member: Dict[str, str],
    result: PanelistResult,
    dispatch_id: str,
    *,
    data_dir: Optional[str] = None,
    project_id: Optional[str] = None,
) -> PanelistResult:
    """Second, cheap extraction of a verdict from a seat's OWN prose report (OI-1434).

    A ``prose_no_fence`` seat reviewed the whole plan and then wrote its judgment in
    sentences. The review exists; only the fence is missing. Rather than throw the review
    away — which is what counting the seat as non-scoring does — this hands the seat's own
    report back to the SAME lane with one job: emit the fenced block that belongs to this
    review, change nothing else.

    ORDER (deliberate, and pinned by test): this runs BEFORE ``run_panel``'s retry. The
    retry re-dispatches the entire seat — the plan, the rubric, a fresh full review at the
    full seat deadline. The re-extraction re-reads a report that already exists and asks
    for one small JSON block at a 120s deadline. Paying the expensive one first while the
    cheap one would have sufficed is pure waste, so the cheap one goes first and a success
    means the retry never fires at all.

    FAILURE CONTRACT — four ways this can fail, one outcome for all four: the seat is
    returned EXACTLY as it came in (``parse_error=True``, ``seat_status=prose_no_fence``,
    non-scoring). A second extraction never upgrades a seat except by producing a real,
    parseable verdict block:

      1. the extra dispatch raises (lane down, timeout, no report file);
      2. the answer is empty;
      3. the answer's frontmatter says the lane's own deadline cut it off (OI-2066);
      4. the answer parses no verdict — no fence, or a fence that will not read.

    Never a pass by default, never a fabricated verdict. The returned result carries
    ``reextraction_dispatch_id`` either way, so a failed attempt is as visible in the seat
    ledger as a successful one.

    ORDER AGAINST R6 (OI-2039, pinned by test): the final-answer fallback runs first,
    inside ``_dispatch_one``. A seat it scored is never re-extracted into another verdict,
    and a seat whose run it refused (``final_answer_refused``) is never handed a verdict
    here. Both come back untouched, with no extraction dispatched and none recorded.
    """
    if result.final_answer_refused or is_scoring(result):
        return result

    def _unchanged(note: str) -> PanelistResult:
        """Hand the seat back exactly as it came in, with the reason appended."""
        result.reextraction_dispatch_id = dispatch_id
        result.error = f"{result.error}; {note}" if result.error else note
        return result

    # K3-1b: the re-extraction is its own model call, so its own run and its own
    # execution id — never the seat's line booked a second time.
    execution_id = gate_status.new_execution_id()
    started = datetime.now(timezone.utc)
    extraction_exc: Optional[BaseException] = None
    answer = ""
    try:
        answer = dispatcher(
            member["provider"], member["model_arg"],
            build_verdict_reextraction_instruction(result.raw_text),
            dispatch_id,
        )
    except Exception as exc:  # vnx-silent-except: a failed re-extraction leaves the seat exactly as it was
        extraction_exc = exc
    _book_seat_attempt(
        member, execution_id=execution_id, dispatch_id=dispatch_id, started=started,
        ended=datetime.now(timezone.utc), error=extraction_exc,
        data_dir=data_dir, project_id=project_id, report_text=answer,
    )
    if extraction_exc is not None:
        return _unchanged(f"verdict re-extraction failed: {extraction_exc}")
    if not (answer or "").strip():
        return _unchanged("verdict re-extraction returned an empty answer")
    # OI-2066: an answer the lane's own deadline cut off is no answer, even
    # when a fence in it would parse.
    deadline = lane_deadline_detail(answer)
    if deadline is not None:
        return _unchanged(f"verdict re-extraction was cut off: {deadline}")
    parsed = parse_verdict(answer)
    if parsed["parse_error"]:
        return _unchanged(
            f"verdict re-extraction produced no readable block ({parsed['rationale']})"
        )
    return PanelistResult(
        label=result.label, provider=result.provider, model=result.model,
        verdict=parsed["verdict"], blocking_findings=parsed["blocking_findings"],
        rationale=parsed["rationale"], parse_error=False,
        dispatched=True, no_verdict=False,
        # The seat's report path stays the ORIGINAL report: that is where the review
        # lives. The re-extraction id is carried separately so the provenance of the
        # VERDICT (a second governed dispatch) is never confused with the provenance of
        # the REVIEW.
        report_path=result.report_path,
        seat_status=SEAT_SCORED_VIA_REEXTRACTION,
        reextraction_dispatch_id=dispatch_id,
    )


def _find_repo_root(start: Path) -> Optional[Path]:
    """Walk ``start`` and its parents for a ``.git`` marker (dir or file).

    Subprocess-free mirror of ``project_root.resolve_project_root``'s git
    resolution: a worktree's ``.git`` is a FILE, a normal checkout's is a
    directory — ``exists()`` covers both. The canonical helper is not used here
    because it shells out through ``subprocess.run``, which the dispatcher-env
    tests mock and count (they assert exactly one subprocess call per panel).
    """
    for d in [start, *start.parents]:
        if (d / ".git").exists():
            return d
    return None


def _resolve_seat_ledger_path(data_dir: Optional[str]) -> Optional[Path]:
    """Resolve the per-seat verdict ledger path, or ``None`` with no repo anchor.

    The governed path (``planning_cli plan-gate run`` -> ``run_panel``) always
    passes ``data_dir``; the repo root is resolved by the ``.git`` marker so the
    seat ledger lands next to the ``plan-gates.ndjson`` evidence ledger under
    ``.vnx-attest/``. A caller with no ``data_dir`` (e.g. a test injecting a
    dispatcher) gets ``None`` and skips persistence unless it passes
    ``seat_ledger_path`` explicitly (OI-888).

    Resolution order is CWD-first (OI-1145): the panel runs with the governed
    project as its working directory, so ``Path.cwd()`` is the project root. A
    ``__file__``-first walk anchors on this file's own checkout instead — the
    fabric keystone in a central install — and lands the seat ledger in the
    read-only version tree, never the project. ``__file__`` remains only as the
    fallback for callers not running inside a project checkout.
    """
    if not data_dir:
        return None
    root = _find_repo_root(Path.cwd()) or _find_repo_root(Path(__file__).resolve().parent)
    if root is None:
        return None
    return root / SEAT_LEDGER_RELPATH


def _emit_seat_records(
    results: List[PanelistResult],
    *,
    track_id: str,
    project_id: str,
    seat_ledger_path: Optional[Path],
    single_vendor: Optional[Dict[str, Any]] = None,
) -> None:
    """Append one append-only, hash-chained ``plan_gate_seat`` record per panelist.

    Best-effort and non-raising: seat persistence must never break the gate it
    hangs off (same contract as ``plan_gate_evidence.emit_plan_gate_pass``). Each
    record carries the panelist id, model, the effective verdict (``abstain`` for
    a non-scoring lane, ``no-verdict`` for a lane that never delivered — OI-1066),
    and whether a report was returned at all — the durable per-seat signal the
    effectiveness probe reads. Previously nothing survived beyond the single
    resolved ``plan_gate_pass`` record (OI-888). ``single_vendor`` fields go into every
    record; without them the record has no extra key.
    """
    if not seat_ledger_path or not results:
        return
    try:
        from ndjson_hash_chain import append_chained_entry  # noqa: PLC0415
        now = datetime.now(timezone.utc).isoformat()
        for result in results:
            # OI-1066: a no-verdict seat (lane timed out / synthesized / no file)
            # records its OWN effective verdict, distinct from ``abstain`` — so
            # historical analysis can separate "the model abstained" (it answered
            # but its fence would not parse) from "the lane was down" (it never
            # delivered). A scoring seat records its real verdict; a parse_error
            # seat records ``abstain`` (unchanged 2026-06-24 behaviour).
            if result.no_verdict:
                effective_verdict = "no-verdict"
            elif result.dispatched and not result.parse_error:
                effective_verdict = result.verdict
            else:
                effective_verdict = "abstain"
            record = {
                "type": SEAT_RECORD_TYPE,
                "track_id": track_id,
                "project_id": project_id,
                "panelist_id": result.label,
                "model": result.model,
                "verdict": effective_verdict,
                "responded": result.dispatched,
                "parse_error": result.parse_error,
                "no_verdict": result.no_verdict,
                # OI-1434: the NAMED reason, alongside the three booleans it
                # subsumes. Written on every record (empty string when the result
                # was built without one) so a later sweep can tell a same-schema
                # "not classified" from an older-schema record that never had the
                # field at all — the same missing-vs-empty contract record_round
                # holds for its governance fields.
                "seat_status": result.seat_status,
                "run_at": now,
                **(single_vendor or {}),
            }
            # Provenance: this seat's verdict did not come from its own report but
            # from a second, governed extraction dispatch over the same lane. The
            # id is written whenever an extraction was ATTEMPTED — a failed attempt
            # is as much a fact about this seat as a successful one.
            if result.reextraction_dispatch_id:
                record["reextraction_dispatch_id"] = result.reextraction_dispatch_id
            # R6 (OI-2039): why the final-answer fallback refused this seat's run.
            if result.final_answer_refused:
                record["final_answer_refused"] = result.final_answer_refused
            # OI-839: carry the raw lane output on parse-error records so the
            # unparseable text is preserved in the durable, hash-chained ledger
            # for diagnosis — a later parser hardening can be built against the
            # REAL failure mode instead of a guessed one.
            if result.parse_error and result.raw_text:
                record["raw_output"] = result.raw_text
            append_chained_entry(seat_ledger_path, record)
    except Exception:  # vnx-silent-except: seat persistence must never break the gate
        return


def _with_truncation_note(summary: Dict[str, Any], doc_truncation: Dict[str, Any]) -> Dict[str, Any]:
    """*summary* with a quantified note in its rationale when the plan doc was truncated.

    The gate must never certify a verdict while silently hiding that it only read
    PART of the plan — fold an explicit, quantified note into the rationale (the one
    field every consumer — CLI text, --json, callers reading result["summary"]) already
    surfaces, alongside the structured detail ``run_panel`` returns for a caller that
    wants the exact counts.
    """
    if not doc_truncation["truncated"]:
        return summary
    pct = 100.0 * doc_truncation["kept_chars"] / doc_truncation["original_chars"]
    return {
        **summary,
        "rationale": (
            summary["rationale"]
            + f"; PLAN DOC TRUNCATED: gate read {doc_truncation['kept_chars']} of "
            f"{doc_truncation['original_chars']} chars ({pct:.1f}%) — verdict may be "
            "based on an incomplete plan"
        ),
    }


def _with_switched_off_note(summary: Dict[str, Any], left_out: List[Dict[str, str]]) -> Dict[str, Any]:
    """*summary* with the switched-off seats named in its rationale, the decision text
    every consumer surfaces. A verdict reached without a seat the operator switched off
    says so; it never reads as the full panel's verdict."""
    note = switched_off_note(left_out)
    if not note:
        return summary
    return {**summary, "rationale": f"{summary['rationale']}; {note}"}


def _panel_outcome(
    summary: Dict[str, Any], results: List[PanelistResult], *,
    track_id: str, project_id: str, doc_truncation: Dict[str, Any],
    switched_off_seats: Optional[List[Dict[str, str]]],
) -> Dict[str, Any]:
    """Render findings counts in the existing rationale, without a stored count field."""
    counts = count_blocking_findings([f for r in results for f in r.blocking_findings])
    summary = {
        **summary,
        "rationale": summary["rationale"] + "; blocking findings: " + ", ".join(
            f"{prefix}={count}" for prefix, count in counts.items()
        ),
    }
    summary = _with_truncation_note(summary, doc_truncation)
    summary = _with_switched_off_note(summary, switched_off_seats or [])
    outcome = {
        "track_id": track_id, "project_id": project_id,
        "decision": summary["decision"], "summary": summary,
        "panelists": [r.__dict__ for r in results], "doc_truncation": doc_truncation,
    }
    if switched_off_seats:
        outcome["switched_off_seats"] = list(switched_off_seats)
    return outcome


def _run_seat(
    member: Dict[str, str],
    *,
    dispatcher: DispatcherFn,
    extraction_lane: Callable[[], DispatcherFn],
    instruction: str,
    track_id: str,
    archive_base: Optional[Path],
    retries: int,
    data_dir: Optional[str] = None,
    project_id: Optional[str] = None,
) -> PanelistResult:
    """One seat's verdict: dispatch, re-extract a prose review, retry a flake.

    One dispatch, plus up to ``retries`` retries when the lane flakes (a dispatch
    failure or an unparseable verdict). The first SCORING verdict wins and
    short-circuits; if a retry also flakes its (still non-scoring) result is kept,
    which then abstains via apply_panel_rule. Each attempt is a fresh governed
    dispatch id so it lands its own report -> receipt.

    OI-1434: in FRONT of that retry sits the cheap step. A seat whose report is
    prose_no_fence has already done the review; only the block is missing.
    Re-extracting it costs one small call at a 120s deadline, where the retry
    costs a whole second review at the full seat deadline. So: dispatch ->
    (prose? re-extract) -> retry. The re-extraction budget is per SEAT per ROUND,
    not per attempt — the retry does not refill it (REEXTRACTION_BUDGET_PER_SEAT).
    """
    result: PanelistResult
    reextractions_left = REEXTRACTION_BUDGET_PER_SEAT
    for _ in range(retries + 1):
        did = f"plan-gate-{track_id}-{member['label']}-{uuid.uuid4().hex[:8]}"
        result = _dispatch_one(
            dispatcher, member, instruction, did, archive_base,
            data_dir=data_dir, project_id=project_id,
        )
        # OI-1066: a no-verdict seat (lane timed out / governance-synthesized) is
        # retryable too — the lane may deliver on a fresh dispatch id.
        if is_scoring(result) or review_content_check.REJECT_CODE in result.error:  # a refused seat is not run again
            break
        # R6: a seat whose run the final-answer fallback refused is not re-extracted.
        if (result.seat_status == SEAT_PROSE_NO_FENCE and reextractions_left > 0
                and not result.final_answer_refused):
            reextractions_left -= 1
            result = _reextract_verdict(
                extraction_lane(), member, result, f"{did}-reextract",
                data_dir=data_dir, project_id=project_id,
            )
            if is_scoring(result):
                break  # the review was readable after all — the retry never fires
    return result


def _silence_is_no_verdict(results: List[PanelistResult]) -> List[PanelistResult]:
    """Under one vendor a seat that did not score is ``no-verdict``, never an abstention (ADR-131, decision 7)."""
    return [r if is_scoring(r) else replace(r, no_verdict=True) for r in results]


def _blocked(results: List[PanelistResult]) -> bool:
    """True when a seat that scored returned BLOCK: the one verdict that escalates (P2)."""
    return any(is_scoring(r) and r.verdict == "block" for r in results)


def second_seat_from_start(dispatch_paths: Optional[List[str]]) -> Optional[str]:
    """Why the escalation seat reads a plan from the start, or None.

    The second case for the second seat, next to a BLOCK (``_blocked``): a plan
    whose dispatch paths fall in the schema or security class
    (``smart_router.plan_scope_path_category``) gets both seats in its first
    round, and so does one with a path that leaves the repository, which no
    class can clear. After those, a path in an irreversible category
    (``smart_router.irreversible_path_category``: schema-migration,
    receipt-format, fleet-default, in that order) does too (ADR-030, amendment
    2026-10-25). Returns the class and the first path that put it there,
    normalised as it was classified.
    """
    import smart_router

    paths = list(dispatch_paths or [])
    classes = {
        smart_router.PLAN_SCOPE_SCHEMA, smart_router.PLAN_SCOPE_SECURITY,
        smart_router.PLAN_SCOPE_OUTSIDE_REPO,
    }
    for path in paths:
        category = smart_router.plan_scope_path_category(path)
        if category in classes:
            return f"{category} path {smart_router.normalize_dispatch_path(path)}"
    first_by_category: Dict[str, str] = {}
    for path in paths:
        category = smart_router.irreversible_path_category(path)
        if category:
            first_by_category.setdefault(category, path)
    for category in smart_router.IRREVERSIBLE_CATEGORY_PRECEDENCE:
        if category in first_by_category:
            path = smart_router.normalize_dispatch_path(first_by_category[category])
            return f"irreversible {category} path {path}"
    return None


def run_panel(
    doc_path: str | Path | None = None,
    *,
    doc_text: Optional[str] = None,
    track_id: str,
    project_id: Optional[str] = None,
    panel: Optional[List[Dict[str, str]]] = None,
    dispatcher: Optional[DispatcherFn] = None,
    data_dir: Optional[str] = None,
    timeout_seconds: Optional[int] = None,
    seat_ledger_path: Optional[Path] = None,
    reextract_dispatcher: Optional[DispatcherFn] = None,
    escalation_seat: Optional[Dict[str, str]] = None,
    quorum: Optional[int] = None,
    switched_off_seats: Optional[List[Dict[str, str]]] = None,
    single_vendor: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Run the plan-first panel over ``doc_path`` (or ``doc_text``) and return the verdict.

    Exactly one plan source is required: ``doc_text`` when the caller already
    holds the plan text (e.g. a track's ``goal_state`` standing in for the doc),
    otherwise the text is read from ``doc_path``. ``doc_text`` wins when both are
    given. ``dispatcher`` is injectable; when omitted the governed
    provider_dispatch dispatcher is used. Returns a dict with the overall
    ``decision`` (PASS|REVISE|BLOCK, or INFRA_FAIL when no lane produced a
    readable verdict — an infrastructure failure, not a plan judgment), the rule
    ``summary``, and per-panelist detail.

    ``timeout_seconds`` (OI-1068): the per-seat deadline a panelist has before its
    lane times out and the seat books a fabricated abstention. ``None`` (the
    default) resolves to ``DEFAULT_SEAT_TIMEOUT_SECONDS`` (900) via
    ``_seat_timeout``. An
    explicit kwarg (the ``--seat-timeout`` CLI flag) wins outright. Only the
    default dispatcher consumes it; an injected ``dispatcher`` ignores it.

    ``reextract_dispatcher`` (OI-1434): the lane the SECOND extraction runs on for a
    seat that reviewed in prose. When ``run_panel`` builds its own dispatcher it
    builds a second one at the much shorter re-extraction deadline
    (``DEFAULT_REEXTRACTION_TIMEOUT_SECONDS``, 120) — the extraction re-reads an
    existing report and emits one JSON block, so it has no business holding a
    900-second seat deadline. That second lane is built LAZILY, on the first seat
    that needs it, so a round in which every seat emits its fence builds exactly
    one lane as before. An INJECTED ``dispatcher`` is reused for both calls unless
    a separate one is passed: a test double has no deadline, and the two calls are
    told apart by their instruction and their dispatch id (``<seat-id>-reextract``),
    never by which lane object served them.

    ``escalation_seat`` and ``quorum`` (P2): ``planning_cli`` passes them from
    ``compose_panel``. When a seat in ``panel`` returns BLOCK, the escalation seat
    reads the same plan in the same run, before anything is decided, and the rule
    then decides over every verdict with ``quorum``. A REVISE does not escalate.
    Without them the run is exactly the seats in ``panel`` under the rule's own
    quorum, as before.

    ``switched_off_seats`` (provider switch): the seats ``apply_provider_switch``
    left out of this run. They are never dispatched and never booked; they are
    named in the rationale (the round's decision text) and returned under
    ``switched_off_seats``.

    ``single_vendor`` (ADR-131): ``PanelComposition.single_vendor``. Its fields go into each
    seat record, and a seat without a readable verdict counts as ``no-verdict``.

    ``project_id`` (K3-1b): the tenant the round's cost lines and seat records
    belong to. Omitted means the STORE's own tenant (ADR-007), resolved from
    ``data_dir``'s path, never the ambient ``VNX_PROJECT_ID``.

    An unavailable or invalid proportionality skill returns INFRA_FAIL with
    the named rubric error in the summary, before any seat is dispatched.
    """
    panel = panel or default_panel()
    # ADR-007 / K3-1b: an unnamed project is the STORE's tenant, resolved once
    # here so the cost lines, the seat records and the returned outcome all name
    # the same project — never the ambient env behind the caller's back.
    project_id = project_id or _store_project_id(data_dir)
    resolved_timeout = _seat_timeout(timeout_seconds)
    caller_supplied_lane = dispatcher is not None
    dispatcher = dispatcher or _make_default_dispatcher(data_dir, resolved_timeout)

    # The extraction lane. An injected dispatcher serves both calls (a test double
    # has no deadline, and the two calls are told apart by their instruction and
    # dispatch id, never by which object served them). Otherwise it is built
    # LAZILY on the first seat that actually needs it: most rounds see no
    # prose_no_fence seat at all, and a lane nobody calls should not be built.
    reextract_lane: Optional[DispatcherFn] = reextract_dispatcher
    if reextract_lane is None and caller_supplied_lane:
        reextract_lane = dispatcher

    def _extraction_lane() -> DispatcherFn:
        nonlocal reextract_lane
        if reextract_lane is None:
            reextract_lane = _make_default_dispatcher(data_dir, _reextraction_timeout())
        return reextract_lane

    if doc_text is None:
        if doc_path is None:
            raise ValueError("run_panel: a plan source is required — pass doc_path or doc_text")
        doc_text = Path(doc_path).read_text(encoding="utf-8")
    doc_truncation = _doc_truncation_info(doc_text)
    try:
        instruction = build_plan_review_instruction(doc_text, track_id)
    except ProportionalityRubricError as exc:
        return _panel_outcome(
            _decision("INFRA_FAIL", 0, 0, 0, str(exc)), [],
            track_id=track_id, project_id=project_id, doc_truncation=doc_truncation,
            switched_off_seats=switched_off_seats,
        )

    retries = _panel_retry_count()
    # R6 (OI-2039): the data dir the seats' lanes write their event archives under.
    # Only an explicit one: the governed caller (planning_cli) always passes it.
    archive_base = Path(data_dir) if data_dir else None

    def _seat(member: Dict[str, str]) -> PanelistResult:
        return _run_seat(
            member, dispatcher=dispatcher, extraction_lane=_extraction_lane,
            instruction=instruction, track_id=track_id,
            archive_base=archive_base, retries=retries,
            data_dir=data_dir, project_id=project_id,
        )

    results = [_seat(member) for member in panel]
    if escalation_seat is not None and _blocked(results):
        results.append(_seat(escalation_seat))
    if single_vendor:
        results = _silence_is_no_verdict(results)

    summary = apply_panel_rule(results, quorum=quorum)
    if seat_ledger_path is None:
        seat_ledger_path = _resolve_seat_ledger_path(data_dir)
    _emit_seat_records(
        results, track_id=track_id, project_id=project_id, seat_ledger_path=seat_ledger_path, single_vendor=single_vendor,
    )
    return _panel_outcome(
        summary, results, track_id=track_id, project_id=project_id,
        doc_truncation=doc_truncation, switched_off_seats=switched_off_seats,
    )


def build_decision_ref(
    decision: str,
    panelists: List[Dict[str, Any]],
    *,
    reports_base: str = "unified_reports",
    source: str = "plan-gate",
    set_at: Optional[str] = None,
) -> str:
    """Render the JSON ``decision_ref`` payload for a plan-gate round (OI-1190).

    ``panelists`` is ``run_panel``'s ``panelists`` list (the ``PanelistResult.__dict__``
    form). ``reports`` collects every panelist that actually delivered a report
    (``dispatched`` is True — a report file exists on disk); ``rejected_alternatives``
    collects the scoring block/revise panelists with their findings + rationale, so the
    reasons an approach was rejected survive on the track rather than only in the
    name-pattern-matchable report files. Returns a compact JSON string (the
    ``tracks.decision_ref`` payload written via ``tracks.set_decision_ref``).
    """
    reports: List[str] = []
    rejected: List[Dict[str, Any]] = []
    for p in panelists:
        report_path = (p.get("report_path") or "").strip()
        if p.get("dispatched") and report_path:
            path = report_path if report_path.endswith(".md") else f"{report_path}.md"
            reports.append(f"{reports_base}/{path}")
        # A rejected alternative is a SCORING block/revise verdict: the lane actually
        # reviewed the plan and gave concrete reasons. parse_error (fail-safe revise)
        # and no_verdict (synthesized) lanes saw no real verdict — no reason to record.
        if (
            p.get("dispatched")
            and not p.get("parse_error")
            and not p.get("no_verdict")
            and str(p.get("verdict", "")).lower() in ("block", "revise")
        ):
            rejected.append({
                "panelist": p.get("label", ""),
                "verdict": str(p.get("verdict", "")).lower(),
                "findings": list(p.get("blocking_findings") or []),
                "rationale": str(p.get("rationale", "")),
            })
    payload = {
        "reports": reports,
        "decision": decision,
        "rejected_alternatives": rejected,
        "set_at": set_at or datetime.now(timezone.utc).isoformat(),
        "source": source,
    }
    return json.dumps(payload, sort_keys=True)
