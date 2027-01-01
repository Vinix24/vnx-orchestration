"""Audit and recording helpers for gate execution.

Extracted from gate_runner.py. All functions take explicit directory paths
so they can be used without a GateRunner instance.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, NamedTuple, Optional, Tuple, Union

from atomic_io import atomic_write_json, slot_lock
from failure_classification import (
    GATE_EMPTY_PR_DIFF_REASON, GATE_GITHUB_RATE_LIMITED_REASON, GATE_MODEL_AT_CAPACITY_REASON, GATE_QUOTA_REFUSAL_REASON,
)
# The billing table is owned by gate_billing_table, not by this module: the door
# reads it with only scripts/lib on sys.path, and this module's imports
# (governance_receipts -> append_receipt) need scripts/ as well (OI-2022). The
# names are imported here so every existing `from gate_recorder import ...`
# reads the same objects, never a copy.
from gate_billing_table import (
    GATE_BILLING,
    GATE_BILLING_METERED,
    GATE_BILLING_NONE,
    GATE_BILLING_SUBSCRIPTION,
    UnknownGateProvider,
    gate_billing,
    metered_before_subscription,
)
from gate_identity import carry_review_identity, gate_block, REVIEWED_DISPATCH
from governance_emit import _classify_lane_log_text  # the fabric's single quota-marker list — never a second scan
from governance_receipts import emit_governance_receipt, utc_now_iso
import gate_depth
import gate_lane_rows
import gate_status
import provider_reachability
import provider_switch
from publication_guard import text_refusal
from review_report_counts import counts_for_payload

logger = logging.getLogger(__name__)

_GATE_ENV_FLAGS: Dict[str, str] = {
    "gemini_review": "VNX_GEMINI_REVIEW_ENABLED",
    "codex_gate": "VNX_CODEX_HEADLESS_ENABLED",
    "claude_github_optional": "VNX_CLAUDE_GITHUB_REVIEW_ENABLED",
    "ci_gate": "VNX_CI_GATE_REQUIRED",
    "wiring_gate": "VNX_WIRING_GATE_REQUIRED",
}

# How each gate's provider is actually reached. Three KINDS, kept apart because
# their failure modes are different and collapsing them is OI-1490.
#
# PATH_BINARY   the gate drives a CLI that must be on PATH, with a prompt on
#               stdin (gate_runner._build_gate_cmd builds `[binary] + args`).
# HARNESS_LANE  the gate routes through the governed dispatcher
#               (plan_gate_panel._make_default_dispatcher ->
#               provider_dispatch), the SAME lane glm_gate.py/kimi_gate.py
#               already drive: a config-based lane, not a file. The name is
#               the provider string that lane dispatches on, not a file and
#               not a PATH binary: gate_runner calls the dispatcher and feeds
#               the returned report into the artifact pipeline (C6,
#               gate-runner-provider-agnostisch step 1). Its availability is
#               decided by REGISTRATION alone — there is no file on disk for
#               it, and none is expected (dispatch 20260911-c6 step 2:
#               availability measures configuration, not file existence; the
#               existence check made deepseek_gate a dead link, OI-1714).
# DETERMINISTIC the gate's local half runs in-process (or as a local subprocess
#               that needs no network): `deterministic_gate.py`, one row per
#               gate. GE-6/ADR-046 §4: ci_gate's local half classifies the
#               check rows its `gh` read returned, wiring_gate's analyses a
#               diff and greps a checkout. The `gh` read of each stays where it
#               is and keeps its own subprocess; THIS kind is what runs without
#               one. The name is the adapter's own ("local"), not a binary.
#
# Before OI-1490 there was no second kind: a gate absent from the mapping fell
# back to its own NAME as a binary, so `shutil.which("kimi_gate")` failed and
# the gate was booked `provider_not_installed`. Measured in
# gate_execution_audit.ndjson: `binary=kimi_gate found=False` (2026-08-28) and
# six identical `binary=glm_gate found=False` records (2026-08-26). That label
# is wrong three times over — the binary is not missing, it never existed; the
# real runner (scripts/kimi_gate.py) was present the whole time; and
# `provider_not_installed` sits in gate_obligation_runner's
# _TEMPORARY_NOT_EXECUTABLE_REASONS ("installable tomorrow"), so the
# obligation burns bounded retries waiting for an environment change that
# cannot happen.
GATE_PROVIDER_PATH_BINARY = "path_binary"
GATE_PROVIDER_HARNESS_LANE = "harness_lane"
GATE_PROVIDER_DETERMINISTIC = "deterministic"

# The gates that are not harness lanes: PATH binaries and the deterministic
# adapter. They have no model, billing or lane columns, so they are no rows in
# gate_lane_rows.GATE_LANE_ROWS. The harness-lane gates are not listed here.
#
# GE-6: the local half of ci_gate and wiring_gate is the deterministic adapter
# kind. The gate's `gh` READ stays (gate_executor._execute_ci_gate /
# wiring_gate._get_pr_diff); what these rows say is that the checks themselves
# need no subprocess on the network.
_NON_ROW_PROVIDERS: Dict[str, Tuple[str, str]] = {
    "gemini_review": (GATE_PROVIDER_PATH_BINARY, "gemini"),
    "codex_gate": (GATE_PROVIDER_PATH_BINARY, "codex"),
    "claude_github_optional": (GATE_PROVIDER_PATH_BINARY, "gh"),
    "ci_gate": (GATE_PROVIDER_DETERMINISTIC, "local"),
    "wiring_gate": (GATE_PROVIDER_DETERMINISTIC, "local"),
}


def harness_providers(rows: Iterable[gate_lane_rows.GateLaneRow]) -> Dict[str, Tuple[str, str]]:
    """gate -> (harness_lane, lane), one entry per row.

    OI-1714: a harness lane is a config-based lane, not a repo script, so it needs
    no file. R7: claude_gate is a harness lane too; its dispatcher column is
    claude_gate_lane, never provider_dispatch, which refuses claude.
    """
    return {row.gate: (GATE_PROVIDER_HARNESS_LANE, row.lane) for row in rows}


GATE_PROVIDERS: Dict[str, Tuple[str, str]] = {
    **_NON_ROW_PROVIDERS,
    **harness_providers(gate_lane_rows.GATE_LANE_ROWS),
}

# Backward-compatible view: only the gates that really do resolve to a PATH
# binary. Deriving it means the two can no longer drift apart, which is how
# gate_runner.GATE_BINARIES (3 entries) and this one (5) disagreed for months.
_GATE_BINARIES: Dict[str, str] = {
    gate: name for gate, (kind, name) in GATE_PROVIDERS.items()
    if kind == GATE_PROVIDER_PATH_BINARY
}

def resolve_gate_provider(gate: str) -> Optional[Tuple[str, str]]:
    """Return ``(kind, name)`` for a gate, or ``None`` when unregistered.

    ``None`` is deliberately distinguishable from both kinds: an unknown gate
    is a routing bug and must never be reported as a missing binary. There is
    no fall back to the gate's own name — constructing a binary name nobody
    ever shipped is the OI-1490 defect itself, not a convenience.
    """
    return GATE_PROVIDERS.get(gate)


# The reason a review gate is booked under when the operator's provider switch refuses its
# provider family (provider-schakelaar C). Never a reachability fact: a record with this
# reason is ``not_executable``, which neither the reachability feed nor the takeover walk's
# exhaustion check reads as quota, credit or auth.
PROVIDER_SWITCHED_OFF_REASON = provider_switch.REASON_SWITCHED_OFF
LANE_UNSANDBOXED_REASON = provider_switch.REASON_LANE_UNSANDBOXED
CONTENT_CLASS_REASON = "content_class_provider"  # the content check refused the start: booked like the two above


def switch_project_id(state_dir: Optional[Path]) -> Optional[str]:
    """The project a gate's switch decisions are for: the one its own state dir names.

    The state dir is the explicit statement of whose gate this is, so it is passed to the
    switch as the explicit project. ``None`` when it names no project; the switch then
    resolves one itself (``VNX_PROJECT_ID``, then the process's state dir).
    """
    if state_dir is None:
        return None
    import vnx_paths  # deferred import: pulls in data_dir_guard / project_root

    return vnx_paths.project_id_from_state_dir(Path(state_dir)) or None


def gate_never_switched(gate: str) -> bool:
    """True when ``gate``'s family is a class the switch never refuses (decision 2b).

    ``codex_gate`` is codex, the claude gates are claude and the ``gh`` gates are tooling:
    answered from the gate name alone, without reading the switch or resolving a project. A
    gate the family map does not know is not answered here; the switch decides it, and so
    refuses it (fail-closed).
    """
    try:
        family = provider_switch.family_of(gate)
    except provider_switch.UnknownProviderError:
        return False
    return family in provider_switch.NON_SWITCHABLE_CLASSES


def gate_switch_refusal(
    gate: str, *, consumer: str = "review_gate", state_dir: Optional[Path] = None,
) -> Optional[provider_switch.SwitchDecision]:
    """The provider switch's refusal for ``gate``, or ``None`` when it may be called.

    The gate name is the identifier: ``kimi_gate`` decides the ``kimi`` family. A class the
    switch never refuses is answered by :func:`gate_never_switched`. An unregistered gate
    returns ``None``: it has no provider to call, and the caller's own
    ``unsupported_gate_type`` answer stays the one that names it. A registered gate the family
    map does not know is decided, and so refused (fail-closed). Read fresh on every call, so a
    switch change takes effect on the next request.
    """
    if resolve_gate_provider(gate) is None or gate_never_switched(gate):
        return None
    decision = provider_switch.decide(gate, consumer=consumer, project_id=switch_project_id(state_dir))
    return None if decision.allowed else decision


def harness_lane_dispatch_prefix(gate: str) -> str:
    """Return the gate-eigen dispatch-id prefix for a harness-lane gate.

    ``<shortname>-gate-pr`` — the exact shape ``glm_gate.py``/``kimi_gate.py``
    already mint (``glm-gate-pr1839``, ``kimi-gate-pr1840``). Derived from the
    gate name by stripping the ``_gate`` suffix, so the prefix can never drift
    from the identity it belongs to.
    """
    shortname = gate[:-5] if gate.endswith("_gate") else gate
    return f"{shortname}-gate-pr"


def is_gate_eigen_dispatch_id(gate: str, dispatch_id: Optional[str]) -> bool:
    """True when ``dispatch_id`` is the gate's OWN harness-lane identity.

    A POSITIVE check, never a list of known builder ids: the id must start
    with the gate's own prefix AND end in a ``-<digits>`` timestamp tail.
    Any other shape — a builder dispatch-id, a foreign gate's id, a
    runner-refusal slug, an empty id — is not gate-eigen and fails, so a NEW
    form of the same collision fails the same way (OI-1725).

    Scoped to harness-lane gates: a path_binary gate (codex_gate, gemini,
    ci_gate) carries the builder's dispatch-id BY DESIGN and is never judged
    here.
    """
    provider = resolve_gate_provider(gate)
    if provider is None or provider[0] != GATE_PROVIDER_HARNESS_LANE:
        return False
    if not dispatch_id:
        return False
    prefix = harness_lane_dispatch_prefix(gate)
    if not dispatch_id.startswith(prefix):
        return False
    tail = dispatch_id[len(prefix):]
    if "-" not in tail:
        return False
    ts = tail.rsplit("-", 1)[-1]
    return bool(ts) and ts.isdigit()


def gate_dispatch_identity_error(gate: str, dispatch_id: Optional[str]) -> Optional[str]:
    """Return a refusal message when a harness-lane gate's dispatch-id is not
    gate-eigen, else ``None``. See :func:`is_gate_eigen_dispatch_id`.
    """
    provider = resolve_gate_provider(gate)
    if provider is None or provider[0] != GATE_PROVIDER_HARNESS_LANE:
        return None
    if is_gate_eigen_dispatch_id(gate, dispatch_id):
        return None
    return (
        f"{gate} result carries a dispatch-id that is not gate-eigen "
        f"({dispatch_id!r}): a harness-lane gate must sign with its own "
        f"'{harness_lane_dispatch_prefix(gate)}<pr>-<timestamp>' identity, "
        "never the builder's dispatch-id — refusing to book the builder's "
        "report as this gate's verdict (OI-1725)"
    )


def gate_is_available(gate: str, *, state_dir: Optional[Path] = None) -> bool:
    """Availability by REGISTRATION plus lane executability, never path existence.

    dispatch 20260911-c6 step 2. The previous rule — ``<runner_path>.exists()``
    — made availability a statement about a file, which is wrong in two
    directions:

    - a config-based gate (``harness_lane``) is available with NO file at all;
      measuring one made deepseek_gate a dead link (OI-1714), and would make
      kimi_gate/glm_gate silently vanish the day their runner files are
      retired in favour of the lane (step 4);
    - an unknown key must FAIL LOUD, never silently book ``unavailable`` —
      see :class:`UnknownGateProvider`.

    The three kinds:

    - ``path_binary``   the gate drives a CLI: available when the binary is on
      PATH (``shutil.which``). Note this answers "route present", NOT "enabled
      by its env flag" — the env-flag question is a separate concern owned by
      the gate's own availability helper.
    - ``harness_lane``  the gate is config-based: available by registration
      and the operator's provider switch. There is no file to look for, and
      none is expected. A harness-lane gate whose family is switched off is
      not available, so the request-time helpers (``_kimi_gate_available``
      and friends) and every other caller see the same answer; ``state_dir``
      names the project the switch decides for (provider-schakelaar C). A
      switch refusal is not a reachability fact and is never booked as one.
    - ``deterministic``  the gate's local half runs in this process
      (``deterministic_gate``): available by registration, like a harness lane.

    An unregistered gate raises :class:`UnknownGateProvider` — never ``False``,
    never a fallback to a binary name invented from the gate's own name.

    This is PRESENCE and registration, not reachability: a ``codex_gate`` whose
    quota is spent is still "available" here (OI-1454). Whether the provider
    behind a gate answers is measured from real outcomes and read through
    :func:`gate_provider_reachability`.
    """
    provider = resolve_gate_provider(gate)
    if provider is None:
        raise UnknownGateProvider(
            f"{gate} is not a registered gate in gate_recorder.GATE_PROVIDERS — "
            f"register it before asking whether it is available"
        )
    kind, name = provider
    if kind == GATE_PROVIDER_PATH_BINARY:
        return shutil.which(name) is not None
    if kind == GATE_PROVIDER_HARNESS_LANE:
        return gate_switch_refusal(
            gate, consumer="gate_recorder.gate_is_available", state_dir=state_dir,
        ) is None
    if kind == GATE_PROVIDER_DETERMINISTIC:
        # Available by registration, like a harness lane: the local checks run in
        # this process, so there is no file or binary to look for. A missing tool
        # is discovered when a check RUNS and is booked not_executable with its
        # reason there — that is a fact about the run, not about routing here.
        return True
    raise UnknownGateProvider(
        f"{gate} has an unknown provider kind {kind!r} — cannot determine availability"
    )
def gate_provider_reachability(
    gate: str,
    *,
    state_dir: Path,
    now: Optional[float] = None,
) -> Optional[provider_reachability.Reachability]:
    """Measured reachability of the provider behind ``gate``, or ``None`` when
    the gate has no provider key to measure (unregistered, or a registered name that
    is not a provider key).

    Reads recorded outcomes only, so an unasked provider is ``unmeasured`` and
    never ``reachable``. ``state_dir`` is explicit: the caller says whose
    record to read, this never falls back to ambient environment.
    """
    provider = resolve_gate_provider(gate)
    if provider is None or not provider_reachability.is_valid_provider_key(provider[1]):
        return None
    return provider_reachability.get(provider[1], state_dir=state_dir, now=now)


# The reason a quota/credit refusal is booked under. Re-exported from
# failure_classification, which owns it so stop_conditions can reach the same
# value without importing this module (see that constant's own docstring). The
# full measurement and the reasoning behind classifying at write time live at
# is_quota_refusal_text below.
QUOTA_REFUSAL_REASON = GATE_QUOTA_REFUSAL_REASON
GITHUB_RATE_LIMITED_REASON = GATE_GITHUB_RATE_LIMITED_REASON
EMPTY_PR_DIFF_REASON = GATE_EMPTY_PR_DIFF_REASON
MODEL_AT_CAPACITY_REASON = GATE_MODEL_AT_CAPACITY_REASON

# Infrastructure/execution failures — NOT semantic gate verdicts.
# gate_failed means "gate completed with blocking findings"; only emit it for reasons
# that represent a completed gate run with actual blocking findings. Anything else
# (timeouts, crashes, infra errors, validation failures) is execution-level → skip.
EXECUTION_FAILURE_REASONS: frozenset = frozenset({
    # Process lifecycle
    "exit_nonzero", "timeout", "stall", "stalled", "killed",
    # Subprocess / binary
    "subprocess_error", "subprocess_failed", "binary_not_found",
    # Isolated-checkout setup (OI-708)
    "worktree_checkout_failed",
    # Artifact and content issues
    "artifact_materialization_error", "artifact_materialization_failed",
    "empty_review_content", "validation_failed",
    # Network / auth
    "network_error", "auth_error",
    # codex refused the requested model (http 400: not supported for the ChatGPT
    # login, or the CLI is too old for it; OI-2062). The gate never ran, so it
    # books `unavailable` like any execution failure, but under its own name so
    # the refused model is visible instead of a bare exit_nonzero.
    "model_not_supported",
    # The codex model could not be resolved from the registry (unreadable
    # registry or no openai.default_model; OI-2062). The gate never started,
    # exactly like `binary_not_found`: it books `unavailable`.
    "codex_model_unresolved",
    # VNX_CODEX_REVIEW_EFFORT holds a value codex has no reasoning effort for
    # (OI-2288). Refused before the launch, like codex_model_unresolved: the
    # gate never started, so it books `unavailable` under its own name.
    "codex_review_effort_invalid",
    # OI-3230: the review scratch location did not resolve; the gate never started.
    "review_scratch_location_unresolved",
    "read_deny_unavailable",  # read deny for restricted roots not built or not proven; never started
    "connectors_not_closed",  # an MCP server of the codex seat is on, or could not be ruled out; never started
    # GitHub's rate limit refused the diff: no reviewer started; run again after the reset.
    GITHUB_RATE_LIMITED_REASON,
    EMPTY_PR_DIFF_REASON,  # the PR has no change; no reviewer was started
    # The provider had no room for the codex model: no review; run again in a few minutes.
    MODEL_AT_CAPACITY_REASON,
    # ADR-102: the severity re-ask was not run or its answer refused: absence, not a verdict.
    "calibration_not_run", "calibration_refused",
    # The gate ran to completion and investigated nothing (OI-1485). Absence
    # of evidence, exactly like a timeout: the PR was never actually reviewed,
    # so this must book `unavailable` and be re-bought, never `failed` (which
    # would read as a rejected PR) and never `completed` (which would read as
    # a clean review).
    "gate_execution_degenerate",
    # The harness-lane dispatcher (C6 step 1) raised before producing a report
    # (provider_dispatch timeout, missing report, lane outage). An execution
    # failure like any other: the PR was never reviewed, so it books
    # `unavailable`, never `failed`.
    "harness_lane_dispatch_error",
    # A harness-lane gate was handed a non-gate-eigen dispatch-id (OI-1725):
    # the builder's own report would be read back as the gate's verdict, so
    # the run is refused and booked `unavailable`, never `failed` and never a
    # completed verdict.
    "gate_dispatch_identity_invalid",
    # The harness-lane dispatcher returned TEXT instead of raising, but that
    # text's own frontmatter carries a failure_reason: the spawn layer died
    # (quota/auth refusal, proxy outage) before the model ever ran (OI-1748).
    # No verdict was produced, so — exactly like `harness_lane_dispatch_error`
    # two entries up — this books `unavailable`, never `failed` and never a
    # completed verdict.
    "harness_lane_no_model_response",
    # The harness-lane dispatcher returned TEXT whose frontmatter carries a
    # non-zero exit_code but NO failure_reason: the model was invoked (unlike
    # `harness_lane_no_model_response`, where the spawn died before that) and
    # the provider itself answered with an error (a 402 insufficient-balance,
    # some other API failure) that landed as the report body instead of a
    # verdict (OI-1753). No verdict was produced here either, so this books
    # `unavailable` exactly like its sibling — never `failed` and never a
    # completed verdict.
    "harness_lane_exit_nonzero",
    # OI-1887 pre-flight: the harness-lane runner validates and fetches
    # origin/<branch> BEFORE dispatching (gate_worktree.fetch_branch), so the
    # provider worktree can isolate on the PR branch instead of origin/main.
    # An empty/unsafe branch, or a fetch that fails (deleted branch, network),
    # is caught here rather than surfacing deep inside provider_dispatch as a
    # generic harness_lane_dispatch_error — the PR was never reviewed, so this
    # books `unavailable`, never `failed`, and the dispatcher is never called
    # (no run against any ref, main included).
    "harness_lane_branch_unavailable",
    # OI-1887 vangnet: the orchestrator's OWN checkout (HEAD, branch list, or
    # working-tree status) changed during a harness-lane dispatch — the exact
    # shape of the 27-09 incident, where the agent `cd`ed into the main
    # checkout and ran `git fetch`/`git checkout` there instead of staying in
    # its isolated provider worktree. Detected deterministically by comparing
    # a before/after snapshot (see gate_runner._capture_main_checkout_state),
    # regardless of what the dispatch itself returned — a PASS booked while
    # the main checkout was touched is worse than no verdict at all, so this
    # OVERRIDES whatever outcome the dispatch produced. Never auto-repaired:
    # a human decides what to do with the main checkout's new state.
    "harness_lane_touched_main_checkout",
    # The provider refused the run because its quota/credit is spent — a
    # billing state, not a defect in the gate or the PR. Booked `unavailable`
    # like every other non-execution: the PR was never reviewed. See
    # QUOTA_REFUSAL_REASON for why this reason is DERIVED at write time
    # rather than passed in by a caller.
    QUOTA_REFUSAL_REASON,
})


# ---------------------------------------------------------------------------
# Quota refusal — classified at WRITE time, not re-derived by every reader
# ---------------------------------------------------------------------------
#
# Measured 2026-09-17 on the live mission-control store
# (dispatch D-gate-quota-105245). codex hit its ChatGPT weekly limit on three
# consecutive PRs; all three records were booked identically:
#
#     status = unavailable | reason = exit_nonzero
#     reason_detail = "Subprocess exited with code 1: You've hit your usage
#                      limit. Upgrade to Pro ... try again at Sep 19th ..."
#
# The provider named its own cause, in full, in the text. The `reason` ENUM
# recorded only the mechanics: the process exited non-zero — indistinguishable
# from a crash, a malformed prompt, or a segfault.
#
# Which reader survives that, and which does not, is decided purely by whether
# the reader happens to carry its own text scan on top:
#
#   - The review-gate takeover walk survives. `_classify_review_seat_failure`
#     falls through to `_scan_seat_failure_text`, which re-reads the prose in
#     `reason_detail`/`summary` and recovers `lane_exhausted`. Verified on
#     those exact three records. That fallback is not free: it was built in
#     layers (#1683 lane log, BETA3-E1 report text, OI-1477 derived report
#     path) precisely because the reason field never carried the answer.
#   - `stop_conditions._gate_result_cause` does NOT survive. It reads `reason`
#     and nothing else, so it saw `reason:exit_nonzero` three times, concluded
#     "same cause three times, therefore systemic", and tripped E6 — which
#     blocked every dispatch in mission-control on 2026-09-17. E6 was right
#     about what it saw. It was shown the wrong thing.
#
# So the classification belongs HERE, at the single choke point every gate
# failure record flows through, and not in each reader. A reader that has to
# reconstruct the cause from prose is a reader that can forget to.
#
# The reason value itself (:data:`QUOTA_REFUSAL_REASON`) is defined above,
# next to EXECUTION_FAILURE_REASONS which needs it. It deliberately reuses
# `lane_exhausted` — the word the fabric ALREADY uses for this state in
# `_classify_lane_log_text`, `_LANE_EXHAUSTED_MARKERS`,
# `_lane_exhausted_or_expired` and the takeover chain — rather than coining a
# synonym. A second word for one state is a vocabulary that overlaps only by
# agreement, and that fails open the first time a reader knows one word and
# the writer uses the other.

# Reasons that name only the MECHANICS of a failure and no cause at all — the
# process exited, the lane errored — so the provider's own words in
# `reason_detail` are the only statement of cause that exists. Only these may
# be re-booked as a quota refusal.
#
# Deliberately narrow, and the exclusions are the point:
#   - `timeout`/`stall`: a different mechanism. The process never terminated
#     on its own, so whatever text it had emitted before being killed does not
#     describe why it ended.
#   - `gate_runner_missing`, `gate_not_subprocess_routable`,
#     `unsupported_gate_type`, `provider_not_installed`, `provider_disabled`:
#     runner refusals that already name their own cause. Rewriting one of
#     these would claim a provider refused a run it was never asked to do.
#   - `auth_error`, `network_error`, `validation_failed`, ...: already carry a
#     cause; a second, text-derived one would overwrite a measurement with a
#     guess.
_CAUSE_AGNOSTIC_FAILURE_REASONS: frozenset = frozenset({
    "exit_nonzero",
    "subprocess_error",
    "subprocess_failed",
    "harness_lane_dispatch_error",
    "harness_lane_no_model_response",
    "harness_lane_exit_nonzero",
})


def is_quota_refusal_text(reason: str, reason_detail: str) -> bool:
    """Does this failure record's OWN text carry a provider quota marker?

    Classification runs through ``governance_emit._classify_lane_log_text`` —
    the single marker list the fabric already owns
    (``_LANE_EXHAUSTED_MARKERS``), never a second hand-rolled scan here. A
    marker added there for one reader must reach every reader; two lists drift
    the moment one of them is updated.

    ONLY ``reason_detail`` is scanned — never ``failure_reason``, and never
    ``summary``. ``failure_reason`` on a gate result is the TAKEOVER
    ANNOTATION: it carries the text of the gate this seat was handed over
    FROM, not this gate's own failure. Measured on the live
    ``pr-1127-deepseek_gate.json``, which is exactly that trap:

        reason        = gate_runner_missing
        reason_detail = "scripts/deepseek_gate.py does not exist yet"
        failure_reason= "codex_gate unavailable (exit_nonzero): ... You've hit
                         your usage limit ..."

    Scanning ``failure_reason`` there would rebrand "this gate was never
    built" as "this provider is out of quota" — attributing codex's billing
    state to deepseek. ``reason_detail`` is the only field that is always a
    statement about THIS gate's own run.

    Returns False for any reason outside
    :data:`_CAUSE_AGNOSTIC_FAILURE_REASONS`, whatever the text says: a reason
    that already names a cause is a measurement, and this function does not
    get to overrule it.
    """
    if reason not in _CAUSE_AGNOSTIC_FAILURE_REASONS:
        return False
    text = (reason_detail or "").strip()
    if not text:
        return False
    state, _snippet = _classify_lane_log_text(text)
    return state == "lane_exhausted"


# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------


def result_file_path(
    results_dir: Path,
    gate: str,
    pr_number: Optional[int],
    pr_id: str,
) -> Optional[Path]:
    """Return the canonical result file path for a gate execution."""
    if pr_id:
        slug = pr_id.lower().replace("-", "")
        return results_dir / f"{slug}-{gate}-contract.json"
    if pr_number is not None:
        return results_dir / f"pr-{pr_number}-{gate}.json"
    return None


class RequestOnDisk(NamedTuple):
    """The request record on a slot, read under that slot's own lock (GE-4c round 2).

    ``present`` and ``record`` are two fields and not one, because "no request
    was ever written here" and "a request is here that nobody can read" are
    different facts: the first says there is nothing to overwrite, the second
    says there may be, and neither is evidence that the caller's request is the
    one the slot holds.
    """

    path: Path
    present: bool
    record: Optional[Dict[str, Any]]


class RequestRefusal(NamedTuple):
    """A request write a guard refused: the refusal's name and detail, and the record it decided on.

    ``on_disk`` is the record the guard actually read, under the same lock it
    refused under, so a caller never has to re-read a slot to explain itself.
    """

    reason: str
    detail: str
    on_disk: RequestOnDisk


def read_request_record(path: Path) -> RequestOnDisk:
    """The request record at ``path``; a missing file and an unreadable one stay distinguishable."""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return RequestOnDisk(path=path, present=False, record=None)
    # An unreadable request is a REFUSAL for the caller (``present=True,
    # record=None``), never "nothing here": the two states lead to opposite
    # decisions, so this one is returned rather than folded into the absent case.
    except OSError:
        return RequestOnDisk(path=path, present=True, record=None)
    try:
        record = json.loads(raw)
    except json.JSONDecodeError:
        return RequestOnDisk(path=path, present=True, record=None)
    return RequestOnDisk(path=path, present=True, record=record if isinstance(record, dict) else None)


def persist_request(
    requests_dir: Path,
    gate: str,
    payload: Dict[str, Any],
    *,
    pr_number: Optional[int],
    pr_id: str,
    refuse_if: Optional[Callable[[RequestOnDisk], Optional[Tuple[str, str]]]] = None,
) -> Optional[RequestRefusal]:
    """Write a request atomically under its own slot lock (GE-4b); a reader never sees half of one.

    The file name is the result slot's (:func:`result_file_path`). ``commit_gate_outcome`` takes
    this lock inside the result slot's lock, never the other way round.

    ``refuse_if`` (GE-4c round 2): a guard evaluated under the SAME lock,
    against the request record that is on the slot right now, before the
    write. A ``(reason, detail)`` pair it returns is a named refusal: nothing
    is written and the refusal comes back as a :class:`RequestRefusal` with the
    record it was decided on. The guard runs inside the lock on purpose --
    reading the slot first and writing after is the race (a concurrent retry
    landing in between) the guard exists to close.
    """
    path = result_file_path(requests_dir, gate, pr_number, pr_id)
    if path is None:
        return None
    with slot_lock(path):
        if refuse_if is not None:
            on_disk = read_request_record(path)
            refusal = refuse_if(on_disk)
            if refusal:
                return RequestRefusal(reason=refusal[0], detail=refusal[1], on_disk=on_disk)
        atomic_write_json(path, payload)
    return None


def write_skip_rationale(
    state_dir: Path,
    gate: str,
    pr_id: str,
    reason: str,
    reason_detail: str,
    commit_sha: str = "",
) -> None:
    """Append skip-rationale record to NDJSON audit trail (GATE-9).

    ``provider_check`` reports what was actually checked, per gate KIND
    (OI-1490). A lane-routed gate never gets a PATH lookup:
    ``shutil.which("kimi_gate")`` answers a question nobody asked and its
    ``False`` was read for two days as "the provider is missing" while
    scripts/kimi_gate.py sat on disk. A harness-lane gate has nothing to find: it is config-based, its
    route is wired by construction, so ``binary_found`` is True without
    touching the filesystem and ``binary_name`` carries the provider string
    the dispatcher routes on. An unregistered gate says so in
    ``provider_kind`` rather than inventing a binary name from the gate's own
    name.

    ``commit_sha`` (OI-1750) is the head this event is about, when the caller
    has one — a write-refusal audit line without it names the gate and the PR
    but not which head the overwrite guard was protecting, which is the one
    fact a reader needs to tell a live refusal apart from a stale one. Empty
    string, not omitted, so the field stays present and uniform across every
    record this writer produces, even for a caller with no head to report
    (e.g. a GATE-4 skip that fires before any commit is resolved). Every
    not_executable caller (``record_not_executable`` and the three
    ``gate_request_handler.py`` sites that opt out of
    :func:`write_result_guarded`'s own audit line, second OI-1750 finding)
    DOES have a head at this point and passes it here — this is the only
    place that refusal's ``commit_sha`` survives once the guard's own line
    is suppressed.
    """
    provider = resolve_gate_provider(gate)
    if provider is None:
        kind, name, found = "unregistered", "", False
    elif provider[0] == GATE_PROVIDER_HARNESS_LANE:
        kind, name = provider
        found = True
    else:
        kind, name = provider
        found = shutil.which(name) is not None
    env_var = _GATE_ENV_FLAGS.get(gate, "")
    record = {
        "event_type": "gate_skip_rationale",
        "gate": gate,
        "pr_id": pr_id,
        "commit_sha": commit_sha,
        "reason": reason,
        "reason_detail": reason_detail,
        "provider_check": {
            "provider_kind": kind,
            "binary_name": name,
            "binary_found": found,
            "env_flag": env_var,
            "env_value": os.environ.get(env_var, ""),
        },
        "compensating_action": "Manual review or operator override required.",
        "timestamp": utc_now_iso(),
    }
    audit_path = state_dir / "gate_execution_audit.ndjson"
    with open(audit_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, separators=(",", ":")) + "\n")


# ---------------------------------------------------------------------------
# GitHub PR identity
# ---------------------------------------------------------------------------


def _gh_pr_view_json(pr_number: Optional[int], field: str, repo: Optional[str] = None, attempts: int = 1) -> Any:
    """The raw ``gh pr view --json <field>`` value; None on any failure.

    ``repo`` (``owner/repo``) pins the lookup to that repo; without it ``gh``
    infers the repo from the cwd. A call that fails is made up to ``attempts``
    times; an empty or malformed answer is not asked again.
    """
    if not pr_number or shutil.which("gh") is None:
        return None
    repo_args = ["--repo", repo] if repo else []
    for _ in range(attempts):
        try:
            proc = subprocess.run(
                ["gh", "pr", "view", str(pr_number), *repo_args, "--json", field],
                capture_output=True, text=True, timeout=10, check=False,
            )
        except (subprocess.TimeoutExpired, OSError):
            continue
        if proc.returncode == 0:
            break
    else:
        return None
    if not proc.stdout.strip():
        return None
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None
    return data.get(field) if isinstance(data, dict) else None


def _gh_pr_view_field(pr_number: Optional[int], field: str, repo: Optional[str] = None) -> str:
    """Fetch one ``gh pr view --json <field>`` value as text. Returns "" on any failure."""
    return str(_gh_pr_view_json(pr_number, field, repo) or "").strip()


def get_pr_head_sha(pr_number: Optional[int], repo: Optional[str] = None) -> str:
    """Return the PR head commit sha via ``gh pr view --json headRefOid``.

    The PR head sha lives on GitHub, not in the local checkout. A request
    handler running under launchd resolves ``git rev-parse HEAD`` against the
    process cwd (the main checkout), which is not the PR head, so a merge check
    comparing a result's commit_sha to the PR's headRefOid would reject every
    gated merge. This is the single source of truth for the PR head identity;
    callers must not fall back to the local HEAD (OI-1307 / B6).
    """
    return _gh_pr_view_field(pr_number, "headRefOid", repo)


def get_pr_head_branch(pr_number: Optional[int]) -> str:
    """Return the PR head branch name via ``gh pr view --json headRefName``."""
    return _gh_pr_view_field(pr_number, "headRefName")


def get_pr_base_branch(pr_number: Optional[int]) -> str:
    """Return the branch the PR merges into via ``gh pr view --json baseRefName``; "" on any failure.

    The review risk class is read against it (R3b). "" is no default: the
    class of a diff without a base is high (``review_risk_class.base_ref_for``).
    """
    return _gh_pr_view_field(pr_number, "baseRefName")


def get_pr_commit_messages(pr_number: Optional[int]) -> Optional[List[str]]:
    """The messages of the PR's commits via ``gh pr view --json commits``; None when they cannot be read.

    An empty or malformed list is None too: a PR has commits. ``gh`` cuts a long
    headline and puts the rest first in the body, so a trailer stays a whole line.
    """
    commits = _gh_pr_view_json(pr_number, "commits", None, 2)
    if not isinstance(commits, list) or not commits or not all(
            isinstance(c, dict) and isinstance(c.get("messageBody"), str) for c in commits):
        return None
    return [f"{c.get('messageHeadline') or ''}\n{c['messageBody']}" for c in commits]


def get_pr_state(pr_number: Optional[int], *, repo: str) -> str:
    """The state of PR ``pr_number`` in ``repo`` (``owner/name``) via ``gh pr view --json state``.

    ``OPEN``, ``CLOSED`` or ``MERGED``; "" on any failure, and without a repo:
    a PR number names a PR only together with its repo, never the cwd's.
    """
    return _gh_pr_view_field(pr_number, "state", repo) if repo else ""


def get_pr_comment_bodies(pr_number: Optional[int], *, repo: str) -> Optional[List[str]]:
    """The bodies of the comments on PR ``pr_number`` in ``repo`` (``gh pr view --json comments``).

    None when they cannot be read, and without a repo.
    """
    comments = _gh_pr_view_json(pr_number, "comments", repo) if repo else None
    if not isinstance(comments, list):
        return None
    return [str(comment.get("body") or "") for comment in comments if isinstance(comment, dict)]


def close_pr(pr_number: int, comment: str, *, repo: str) -> Tuple[bool, str]:
    """Close PR ``pr_number`` in ``repo`` (``gh pr close --repo``), with ``comment`` unless it is "": ``(closed, why not)``.

    The review-cap tiebreaker's ``terug-naar-plan`` (R2b) closes a PR this
    way. ``gh`` posts the comment before it closes, so a close that fails can
    leave the comment behind. Without a repo nothing is closed: ``gh`` would
    take the cwd's. A ``gh`` that is missing, times out or exits non-zero is
    ``(False, reason)``, never an exception. A comment that holds a secret or a
    private name is left out: the PR is closed and the answer is ``(True, why)``.
    """
    if not repo:
        return False, "no repo given: a PR is never closed in the repo of the cwd"
    if shutil.which("gh") is None:
        return False, "gh is not on PATH"
    refused, detail = text_refusal((("pr_comment", comment),), lambda: f"https://github.com/{repo}") if comment else (None, "")
    if refused:
        logger.warning("PR #%s is closed without its comment: %s (%s)", pr_number, refused, detail)
        comment = ""
    try:
        proc = subprocess.run(
            ["gh", "pr", "close", str(pr_number), "--repo", repo, *(["--comment", comment] if comment else [])],
            capture_output=True, text=True, timeout=60, check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    if proc.returncode != 0:
        return False, (proc.stderr or proc.stdout or "").strip()[:300] or f"gh exited {proc.returncode}"
    return True, f"comment withheld, {refused}: {detail}" if refused else ""


# ---------------------------------------------------------------------------
# Result records
# ---------------------------------------------------------------------------


# The five takeover-provenance fields gate_request_handler
# ._stamp_takeover_annotations stamps onto a request record — mirrored onto
# the result by stamp_request_identity below (B8) but ONLY as a group, and
# ONLY when the request carries ``takeover: true``. ``failure_reason`` is
# deliberately excluded: it is the PREDECESSOR's cause, not this result's, and
# a result-side writer already derives its OWN ``failure_reason``
# (:func:`derive_failure_reason`) — copying the request's here would stomp
# that with the wrong gate's reason.
_TAKEOVER_FIELDS: Tuple[str, ...] = (
    "takeover",
    "takeover_from",
    "takeover_reason",
    "takeover_source_status",
    "takeover_path",
)

# The request fields the round ledger (R1, ``review_rounds``) reads off a verdict:
# the seat the request filled, and an ``--override-b3`` the request applied.
_ROUND_FIELDS: Tuple[str, ...] = ("seat", "override_b3")
# Operator decisions a request carries into its result (R10): the reason of a
# force-rerun from the obligation runner (``gate_run_guard.force_rerun_record``).
_OPERATOR_FIELDS: Tuple[str, ...] = ("force_rerun",)
# ADR-064 besluit 4: the parent chain a request carries into its result (``review_rounds.PARENT_CHAIN_STRING_FIELDS``).
_PARENT_CHAIN_FIELDS: Tuple[str, ...] = ("scope", "parent_head_sha", "parent_round_ref", "delta_base", "changekind", "patch_id",
                                         "full_review_reason")


def stamp_request_identity(
    result_payload: Dict[str, Any],
    request_payload: Dict[str, Any],
) -> Dict[str, Any]:
    """Stamp ``branch`` + ``commit_sha`` from the request onto a result record.

    Also carries the run's ``execution_id`` (K3-2a) when the request has a
    minted one, so every record of a run — not just the success record — names
    the execution it describes.

    OI-1307 (dispatch-20260816-fix1588-poort-b): the merge door's closure check
    matches a review-gate result on BOTH branch (ADR-005) and head sha. Before
    this, no writer stamped either field, so a result never carried the branch
    or commit it was produced against and a branch/sha-scoped merge check could
    only ever reject it as stale. Every writer that books a result from a
    request payload must call this so the evidence is joinable.

    An empty branch is LOUD, not silent: a result without a branch can never
    match a branch-scoped merge check, so the writer must surface that it
    produced evidence that is unjoinable rather than quietly emitting a
    branch-less record. An empty commit_sha is equally loud (B6/A3): a result
    without a head sha can never match a head-sha-scoped merge check.

    B8 (golf B, 2026-09-07): also copies the five takeover-provenance fields
    (:data:`_TAKEOVER_FIELDS`) from the request onto the result, but ONLY
    when the request itself carries ``takeover: true`` (``is True``, never a
    merely-truthy value) — a request without takeover leaves those keys
    ABSENT on the result (their existing meaning), and this never stamps a
    literal ``takeover: false``.
    ``gate_request_handler._stamp_takeover_annotations`` (:665-734) already
    writes these same fields onto BOTH the request and, separately, the
    result record — but the result write only fires ``if
    result_file.exists()`` at stamp time (:711). A successor gate
    (glm_gate.py/kimi_gate.py) that writes its OWN terminal result later —
    after that stamp already ran and found no result file yet — never
    inherited the annotation, even though every production writer of a
    result record reaches disk through this function. Copying the fields
    here, unconditionally on every call, closes that ordering gap for every
    writer at once instead of requiring each one to remember it separately.
    Every request that legitimately carries ``takeover: true`` sets all five
    fields together (see ``_stamp_takeover_annotations``), so a plain
    ``.get()`` with no additional per-field presence check is enough.

    Gate profile (gate-profiel P6, B15): also copies ``profile``, ``profile_source`` and
    ``profile_error`` from the request onto the result, so the ``review_gate_result``
    receipt, which reads them off the result payload, names the profile the request
    resolved. ``gate_request_handler`` writes them inside the request's ``review_seats``
    record (``ReviewSeats.to_record``); a top-level key on the request wins over that
    record. Only a non-empty text is copied, so a request from before P6 leaves the keys
    ABSENT and the receipt reads as unknown, never as ``standard``. A value the result
    already carries is never overwritten.
    """
    branch = (request_payload.get("branch") or "").strip()
    if not branch:
        logger.warning(
            "gate_recorder.stamp_request_identity: request payload for gate=%r "
            "pr_id=%r carries no branch — the result record will not match any "
            "branch-scoped merge check (OI-1307)",
            request_payload.get("gate"),
            request_payload.get("pr_id"),
        )
    commit_sha = (request_payload.get("commit_sha") or "").strip()
    if not commit_sha:
        logger.warning(
            "gate_recorder.stamp_request_identity: request payload for gate=%r "
            "pr_id=%r carries no commit_sha — the result record will not match any "
            "head-sha-scoped merge check (OI-1307)",
            request_payload.get("gate"),
            request_payload.get("pr_id"),
        )
    result_payload["branch"] = branch
    result_payload["commit_sha"] = commit_sha
    if request_payload.get("takeover") is True:
        for field in _TAKEOVER_FIELDS:
            result_payload[field] = request_payload.get(field)
    # R1: the seat the request filled and an applied --override-b3 travel with the
    # verdict, so the round ledger books it in that seat, with that override.
    # R10: a force-rerun's reason travels the same way, so the result says why it ran.
    for field in _ROUND_FIELDS + _OPERATOR_FIELDS + _PARENT_CHAIN_FIELDS:
        if request_payload.get(field):
            result_payload[field] = request_payload[field]
    # K3-2a: the run's execution_id travels with the rest of the request's
    # identity, so EVERY record of the run (the success record, a failure
    # record, a not-executable one) carries the id the run was started with.
    # Only a minted id is copied — a request without one (a run that never
    # started) leaves the field absent rather than stamping a placeholder.
    execution_id = request_payload.get(gate_status.EXECUTION_ID_FIELD)
    if gate_status.is_execution_id(execution_id):
        result_payload[gate_status.EXECUTION_ID_FIELD] = execution_id
    for key, value in _profile_receipt_fields(request_payload).items():
        result_payload.setdefault(key, value)
    carry_review_identity(result_payload, request_payload)
    return result_payload


def stamp_codex_launch(record: Dict[str, Any], request_payload: Dict[str, Any]) -> None:
    """Copy the model and reasoning effort codex was launched with onto a record (OI-2288).

    ``gate_runner._build_gate_cmd`` puts both on the request under
    ``codex_launch`` when it builds the codex command. The result record of a
    finished run (``gate_artifacts``) and the record of a failed one
    (:func:`record_failure`: a timeout, a stall, a degenerate run) both read
    them here, so an effort comparison counts the runs that failed too. A
    request without ``codex_launch``, or with one that is not a dict, never
    launched codex with a known setting and stamps nothing.
    """
    codex_launch = request_payload.get("codex_launch")
    if isinstance(codex_launch, dict):
        record["model"] = str(codex_launch.get("model") or "")
        record["reasoning_effort"] = str(codex_launch.get("reasoning_effort") or "")


class ResultOverwriteRefused(ValueError):
    """A write would replace a terminal, evidenced gate result with a less
    decided one (OI-1469/OI-1470)."""


class RoundRefused(ResultOverwriteRefused):
    """The round ledger refuses this verdict (R1): its seat already has a verdict
    on this head, or the codex seat of a PR at the B3 cap has no override.

    A :class:`ResultOverwriteRefused`, so every writer's existing refusal path
    handles it: the record is not written and nothing is published.
    ``reason`` is ``review_rounds.REFUSED_VERDICT_ON_HEAD`` or ``REFUSED_B3_CAP``.
    """

    def __init__(self, message: str, *, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


def _book_round(result_path: Path, payload: Dict[str, Any], *, gate: str) -> None:
    """Book a review-seat verdict in the round ledger before its result record lands (R1).

    Runs inside the result slot's lock, after the overwrite guard admitted the
    write and before ``_write_result_atomic``. A refusal raises
    :class:`RoundRefused`; a ledger that cannot be read or written raises
    ``review_rounds.RoundLedgerError`` (an ``OSError``), so the run fails and no
    verdict is published. Anything that is no review-seat verdict passes
    through untouched (``review_rounds.book_result_verdict``).
    """
    # Deferred: review_rounds reads review_seats (and closure_verifier) at call time.
    import review_rounds

    existing = _read_existing_result(result_path)
    try:
        review_rounds.book_result_verdict(
            result_path, payload, gate=gate, on_disk=existing if isinstance(existing, dict) else None,
        )
    except review_rounds.RoundRefusal as exc:
        logger.warning("gate_recorder: round ledger refuses %s verdict pr=%s — %s", gate, payload.get("pr_number"), exc)
        raise RoundRefused(str(exc), reason=exc.reason) from exc


def result_is_for_head(result: Dict[str, Any], head_sha: str) -> bool:
    """Does this result record judge ``head_sha``? (OI-1668)

    A gate verdict is a statement about ONE commit. The result record carries
    the commit it judged in ``commit_sha`` (stamped by
    :func:`stamp_request_identity` on every production writer), and the merge
    door already joins on exactly that field — a result whose ``commit_sha``
    is not the PR head is not evidence the door can use.

    Three answers, and the third is why this is a function rather than a
    comparison written out at each call site:

    - ``head_sha`` is empty: the head is UNKNOWN, not different. ``gh`` may be
      absent, unauthenticated or rate-limited, and a lookup failure must never
      silently reclassify existing evidence. Returns True — every caller then
      behaves exactly as it did before this function existed.
    - the record's ``commit_sha`` is empty: it belongs to NO head, so it is
      not this one's. Returns False. Callers log that loudly; an unanchored
      verdict losing its slot is something an operator has to be able to see.
    - both present: a plain equality. Never a prefix match — an abbreviated
      sha and a full one are two different strings, and accepting a prefix
      would let a 7-char collision pass as evidence.
    """
    if not (head_sha or "").strip():
        return True
    return (result.get("commit_sha") or "").strip() == head_sha.strip()


# ``not_executable`` books two different KINDS of fact under one status, and
# only one of them is a statement about the PR (OI-1669).
#
# A PROVIDER refusal — ``provider_not_installed``, ``provider_disabled``,
# ``provider_not_configured``, a quota or auth refusal — says the reader was
# asked and could not answer. That IS evidence about this head: it is the
# record of a gate that was reached for and produced nothing, and the
# OI-1469/OI-1470 protection over it is unchanged.
#
# A ROUTING announcement says nothing about the PR, the provider, or the code.
# It is the EXECUTOR describing itself. The reasons collected here are exactly
# those, and a record carrying one may always be replaced by the gate's own
# result for the same head — including a less-decided one such as
# ``unavailable``.
#
# Measured live twice on 2026-09-07 (T0), PR #1810, in
# ``state/review_gates/results/pr-1810-kimi_gate.json``. The seat walk handed
# kimi_gate the codex seat after codex hit its usage limit (``takeover: true``,
# ``takeover_from: codex_gate``); ``gate_runner.GateRunner.run`` cannot drive a
# script-runner gate, so it booked ``status=not_executable``,
# ``reason=gate_not_subprocess_routable`` with the detail "…it is not a CLI
# this runner can drive with a prompt. Run it directly: python3
# scripts/kimi_gate.py --pr 1810". That very command then failed::
#
#     gate_recorder: REFUSING to overwrite terminal result gate=kimi_gate
#       pr=1810 existing_status='not_executable' with non-terminal
#       status='unavailable'
#     kimi_gate: FAILED to write result record to .../pr-1810-kimi_gate.json
#
# Both records name the same head (``a49cfc81…``), so OI-1668's head scoping
# never engaged. With codex exhausted and its designated successor unable to
# sign, all four review lanes stood still at once.
#
# Deliberately narrow. ``gate_runner_missing`` and ``unsupported_gate_type``
# are the executor talking about itself too, but nothing can write a verdict
# over either of them anyway (no runner on disk; no route to one), so widening
# the hole for them buys nothing and costs the protection. A reason enters
# this set on a measurement, not on a resemblance.
#
# ``provider_switched_off`` (provider-schakelaar C) is the operator's switch
# saying the gate may not be called right now: a statement about this process's
# permission, not about the PR or the provider. Once the family is switched back
# on, the gate's own result for the same head replaces it whatever its status.
NON_VERDICT_NOT_EXECUTABLE_REASONS: frozenset = frozenset({
    "gate_not_subprocess_routable",
    PROVIDER_SWITCHED_OFF_REASON,
    LANE_UNSANDBOXED_REASON,
    CONTENT_CLASS_REASON,
    *provider_switch.VENDOR_REASONS,
})


def is_routing_announcement(result: Dict[str, Any]) -> bool:
    """Is this record the executor describing ITSELF rather than the PR?

    True only for a ``not_executable`` record whose ``reason`` is in
    :data:`NON_VERDICT_NOT_EXECUTABLE_REASONS`. Both halves are required: the
    reason string on its own, carried by a record with any other status, is
    not the shape that was measured, and an escape hatch built for one shape
    must not open for another that merely quotes it.

    A missing, non-string or unrecognised ``reason`` reads as False — the
    default is the protection, never the exemption.
    """
    from gate_status import canonical_status  # noqa: PLC0415

    if canonical_status(result) != "not_executable":
        return False
    reason = result.get("reason")
    if not isinstance(reason, str):
        return False
    return reason.strip() in NON_VERDICT_NOT_EXECUTABLE_REASONS


# OI-1707: three reasons that all say the same thing — the RUNNER could not
# take this path. Distinct from a provider refusal (``provider_not_installed``,
# ``provider_disabled``, ``provider_not_configured``, a quota/auth refusal),
# which is the reader being asked and unable to answer, i.e. a statement about
# the head. The runner reasons are the executor describing itself: the gate is
# not registered (``unsupported_gate_type``), the runner file is not on disk
# (``gate_runner_missing``), or the gate is not a CLI this runner can drive
# with a prompt (``gate_not_subprocess_routable``).
#
# WIDER than :data:`NON_VERDICT_NOT_EXECUTABLE_REASONS` on purpose, because the
# two sets serve different directions. That set (narrow,
# ``gate_not_subprocess_routable`` only) governs whether an EXISTING record
# holds the slot (OI-1669): the other two runner reasons were left out because
# nothing can write a verdict over either of them anyway. This set governs
# whether a NEW record may TAKE the slot (OI-1707): a runner-refusal note must
# never displace a record of what the provider actually did, and all three
# reasons are the runner describing itself — a missing runner or an
# unregistered gate is no more a verdict about the PR than a refused routing
# is. A reason enters this set on a measurement, not on a resemblance.
#
# ``provider_switched_off`` belongs here too: the switch governs calls, never
# evidence (provider-schakelaar C). Switching a family off must not erase what
# its provider already did on this head, an ``unavailable`` outage included, so
# a switch note lands only on an empty slot or over another runner-refusal note.
RUNNER_REFUSAL_NOT_EXECUTABLE_REASONS: frozenset = frozenset({
    "gate_not_subprocess_routable",
    "gate_runner_missing",
    "unsupported_gate_type",
    PROVIDER_SWITCHED_OFF_REASON,
    LANE_UNSANDBOXED_REASON,
    CONTENT_CLASS_REASON,
    *provider_switch.VENDOR_REASONS,
})


def is_runner_refusal(result: Dict[str, Any]) -> bool:
    """Is this record the RUNNER describing itself rather than the gate/PR?

    True only for a ``not_executable`` record whose ``reason`` is in
    :data:`RUNNER_REFUSAL_NOT_EXECUTABLE_REASONS`. Both halves are required,
    mirroring :func:`is_routing_announcement`: the reason string on its own,
    carried by a record with any other status, is not the shape that was
    measured.

    A missing, non-string or unrecognised ``reason`` reads as False — the
    default is that a record is evidence about the gate/PR, never the runner.
    """
    from gate_status import canonical_status  # noqa: PLC0415

    if canonical_status(result) != "not_executable":
        return False
    reason = result.get("reason")
    if not isinstance(reason, str):
        return False
    return reason.strip() in RUNNER_REFUSAL_NOT_EXECUTABLE_REASONS


class _CorruptResult:
    """Sentinel: the result file exists but could not be parsed as a dict.

    Distinct from ``None`` (absent). Absent, empty, and corrupt are three
    different states (OI-1469/OI-1470 advisory) -- an existing file that
    fails to parse might be a torn write left behind by one of the
    non-atomic writers this guard exists to police (blocking-1 is exactly
    that: a raw ``write_text`` with no tmp+replace), and it might be hiding
    a real terminal, evidenced verdict underneath the truncation. Collapsing
    it into "nothing there" would fail the guard OPEN on the one case it
    most needs to fail closed.
    """


_CORRUPT_RESULT = _CorruptResult()


def _read_existing_result(result_path: Path) -> Union[Dict[str, Any], _CorruptResult, None]:
    """Best-effort read of a prior result record.

    Returns ``None`` when the file is genuinely absent, the module-level
    :data:`_CORRUPT_RESULT` sentinel when it exists but could not be parsed
    (OSError, invalid JSON, or JSON that isn't an object), or the parsed
    dict on success. Callers must check for the sentinel explicitly --
    treating it as ``None`` was the OI-1469/OI-1470 advisory gap.
    """
    if not result_path.exists():
        return None
    try:
        data = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return _CORRUPT_RESULT
    return data if isinstance(data, dict) else _CORRUPT_RESULT


def _check_overwrite_guard(
    result_path: Path,
    new_payload: Dict[str, Any],
    *,
    gate: str,
    pr_ref: str,
) -> None:
    """Refuse a write that would downgrade an existing terminal result.

    OI-1469/OI-1470: three independent writers (glm_gate's live run, its
    ``--reprocess`` recovery path, and gate_obligation_runner) land in the
    same ``results/pr-<N>-<gate>.json`` slot with no ordering guarantee —
    whoever writes last wins, even when that write is a provider outage. A
    real, decided verdict (``gate_status.is_terminal`` AND
    ``gate_status.has_complete_evidence`` — contract_hash + report_path both
    present) may only be replaced by another decided, evidenced verdict:
    never by an in-flight/outage status (OI-1470's second glm_gate run:
    ``pass`` -> ``unavailable`` on an OpenRouter 402), and never by an
    evidence-less terminal placeholder such as ``not_executable`` (a
    ``--reprocess`` refusal, or a fresh not_executable booking). A terminal
    record with NO complete evidence (e.g. an existing not_executable) is
    not "decided" and stays freely overwritable — it must not permanently
    freeze the slot.

    OI-1668 scopes all of the above to ONE HEAD. Measured live on PR #1808
    (2026-09-07): codex_gate signed ``completed`` on head ``5fd261fd``, a
    fix-forward moved the head to ``1f8c985f``, and three re-gate attempts
    for the new head were refused — ``write_refused: true``,
    ``attempted_commit_sha: 1f8c985f``. The slot stayed pinned to a verdict
    about code that no longer existed, and the merge door reported ``geen
    review-gate resultaat gevonden voor codex_gate op 1808: merge niet
    toetsbaar``. The guard was comparing decidedness and evidence, and never
    asked which commit either record was about.

    So: when this write names a head (``commit_sha``) the existing record
    does not carry, that record is not evidence about this head and the write
    proceeds — even when it is less decided. That is not a downgrade; there
    was nothing here to downgrade. Everything the guard protected against
    still holds WITHIN one head, which is the only scope in which "this
    verdict is more decided than that one" was ever a meaningful comparison.

    A write with no ``commit_sha`` of its own names no head, so it gets
    today's behaviour unchanged: the escape hatch needs a head to be about,
    and a sha-less writer must not silently lose the protection. The
    asymmetry with an EXISTING record's empty ``commit_sha`` (which does
    yield, loudly) is deliberate — one side is "I cannot say which head this
    write is for", the other is "that record never said which head it
    judged", and only the second is a statement about the record being
    displaced.

    OI-1669 removes one more class of record from the set of things that can
    hold this slot, on a different axis than the head: a ROUTING ANNOUNCEMENT
    (:func:`is_routing_announcement`) is the executor describing what it
    cannot drive, so it is not a verdict at all and yields on every head,
    including this one. Measured on PR #1810 the same day: kimi_gate was
    handed the codex seat, the executor booked
    ``not_executable``/``gate_not_subprocess_routable`` in the slot, and
    kimi's own run — the one that record's detail text tells the operator to
    start — could then not write its ``unavailable``. See
    :data:`NON_VERDICT_NOT_EXECUTABLE_REASONS` for why that is a narrow set
    and why a PROVIDER refusal is not in it.

    OI-1707 closes the OPPOSITE direction of OI-1669, on the SAME axis. OI-1669
    stops a runner-refusal note from HOLDING the slot against the gate's own
    result. OI-1707 stops that same note from TAKING the slot from a real
    provider outcome. Measured 2026-09-10 on PRs #1830/#1832: three poortruns
    recorded real provider outages (``unavailable``: codex usage limit, glm's
    litellm-proxy down, kimi auth refused), and the obligation runner then
    booked its own ``not_executable``/``gate_not_subprocess_routable`` over
    them — ``unavailable`` is deliberately non-terminal, so the old
    ``not is_terminal(existing) -> return`` let the refusal straight through
    and erased the only trace of what the provider actually did. A
    runner-refusal note (:func:`is_runner_refusal`) may now only land on an
    empty slot or over another runner-refusal note; every other existing
    record — a decided verdict, a provider refusal, an ``unavailable`` outage
    — refuses it, after the OI-1668 head scoping so a refusal about a
    DIFFERENT head still lands. The refused note is not lost: the request
    record and the GATE-9 skip-rationale are written around the guarded result
    write regardless of the refusal, so the diagnosis lands without displacing
    the evidence.
    """
    from gate_status import is_terminal, has_complete_evidence, canonical_status  # noqa: PLC0415

    existing = _read_existing_result(result_path)
    if existing is _CORRUPT_RESULT:
        # Advisory (OI-1469/OI-1470): absent, empty, and corrupt are three
        # distinct states. An unreadable-but-present file must never read as
        # "nothing there" -- that fails the guard OPEN on exactly the shape a
        # non-atomic writer (blocking-1's raw ``write_text`` before this fix,
        # and the two writers OI-1472 later routed through the guard) can
        # produce: a torn write over what may have been a decided, evidenced
        # verdict. Refuse rather than guess. Since OI-1472 no production
        # writer left in this tree can create that shape itself -- they all
        # write tmp+replace via write_result_guarded -- but a crash, a full
        # disk, or a foreign writer still can.
        logger.warning(
            "gate_recorder: REFUSING to overwrite unreadable existing result "
            "gate=%s pr=%s path=%s -- the file exists but could not be "
            "parsed; it may be a truncated terminal, evidenced verdict "
            "(OI-1469/OI-1470 advisory)",
            gate, pr_ref, result_path,
        )
        raise ResultOverwriteRefused(
            f"{gate} result for pr={pr_ref!r} at {result_path} exists but is "
            f"unreadable/corrupt -- refusing to overwrite an unverifiable record"
        )
    if existing is None:
        return
    existing_status = canonical_status(existing)
    new_status = canonical_status(new_payload)

    # OI-1668: the existing record judges a different commit (or none at all),
    # so it is not evidence about the head being written now. Two log lines,
    # not one: an operator reading this needs to tell "the head moved on, as
    # it does after every fix-forward" apart from "a verdict that never
    # recorded what it judged just lost its slot", and the second is the one
    # worth chasing. Moved ABOVE the OI-1707 runner-refusal check below so a
    # runner-refusal note about a DIFFERENT head still lands — a refusal about
    # head B is not a downgrade of an outage recorded against head A.
    new_sha = (new_payload.get("commit_sha") or "").strip()
    if new_sha and not result_is_for_head(existing, new_sha):
        existing_sha = (existing.get("commit_sha") or "").strip()
        if not existing_sha:
            logger.warning(
                "gate_recorder: replacing terminal result gate=%s pr=%s "
                "existing_status=%r that carries no commit_sha with status=%r "
                "for head=%s — an unanchored verdict is evidence for no head, "
                "so it cannot hold this slot (OI-1668)",
                gate, pr_ref, existing_status, new_status, new_sha,
            )
        else:
            logger.info(
                "gate_recorder: replacing terminal result gate=%s pr=%s "
                "existing_status=%r recorded against head=%s with status=%r "
                "for head=%s — a verdict about another commit does not gate "
                "this one (OI-1668)",
                gate, pr_ref, existing_status, existing_sha, new_status, new_sha,
            )
        return

    # OI-1707: a runner-refusal note is the executor describing itself — it is
    # not evidence about the head, so it may only land on an empty slot or
    # over another runner-refusal note. It must never displace a record of
    # what the provider actually did: a decided verdict (protected below), a
    # provider-refusal not_executable, or — the measured defect — an
    # ``unavailable`` outage. That outage is deliberately non-terminal, which
    # is exactly why the old ``not is_terminal(existing) -> return`` let this
    # write straight through and erased the only trace of the real provider
    # failure (PRs #1830/#1832, 2026-09-10).
    if is_runner_refusal(new_payload) and not is_runner_refusal(existing):
        logger.warning(
            "gate_recorder: REFUSING to overwrite result gate=%s pr=%s "
            "existing_status=%r with a runner-refusal not_executable "
            "status=%r reason=%r — 'the runner could not take this path' is "
            "not evidence about the PR, so it must never displace a record of "
            "what the provider actually did (OI-1707)",
            gate, pr_ref, existing_status, new_status, new_payload.get("reason"),
        )
        raise ResultOverwriteRefused(
            f"{gate} result for pr={pr_ref!r} carries a real provider outcome "
            f"(status={existing_status!r}) — refusing to overwrite it with a "
            f"runner-refusal not_executable (reason={new_payload.get('reason')!r})"
        )

    if not is_terminal(existing):
        return
    if is_routing_announcement(existing):
        # OI-1669. The record in the slot is the executor saying it cannot
        # drive this gate — a fact about the router, not about the head. It
        # was never evidence, so there is nothing here to downgrade and the
        # write proceeds whatever its status. Checked AFTER the OI-1707
        # runner-refusal check above because that check also covers a
        # runner-refusal note landing over an outage; checked AFTER the
        # corrupt-file refusal, because a torn write may be hiding a decided
        # verdict and "it might have been an announcement" is not something the
        # guard may assume.
        #
        # One-directional: this excuses a record from HOLDING the slot, never
        # licenses one to TAKE it. An announcement written over a decided,
        # evidenced verdict still meets the evidence check below, exactly as
        # it does today.
        logger.info(
            "gate_recorder: replacing routing announcement gate=%s pr=%s "
            "existing_status=%r reason=%r with status=%r — a statement about "
            "what this executor can drive is not a verdict about the PR, so "
            "it does not hold the slot against the gate itself (OI-1669)",
            gate, pr_ref, existing_status, existing.get("reason"), new_status,
        )
        return
    if not is_terminal(new_payload):
        logger.warning(
            "gate_recorder: REFUSING to overwrite terminal result gate=%s pr=%s "
            "existing_status=%r with non-terminal status=%r — an outage or "
            "in-flight status must never erase a decided verdict (OI-1469/OI-1470)",
            gate, pr_ref, existing_status, new_status,
        )
        raise ResultOverwriteRefused(
            f"{gate} result for pr={pr_ref!r} is terminal (status={existing_status!r}) "
            f"— refusing to overwrite with non-terminal status={new_status!r}"
        )
    if has_complete_evidence(existing) and not has_complete_evidence(new_payload):
        logger.warning(
            "gate_recorder: REFUSING to overwrite decided result gate=%s pr=%s "
            "existing_status=%r (complete evidence) with evidence-less terminal "
            "status=%r",
            gate, pr_ref, existing_status, new_status,
        )
        raise ResultOverwriteRefused(
            f"{gate} result for pr={pr_ref!r} carries complete evidence "
            f"(status={existing_status!r}) — refusing to overwrite with "
            f"evidence-less status={new_status!r}"
        )


# A CAUSE, not a category. Measured 2026-08-30 over 501 non-pass gate-result
# records across every project store (non-pass defined canonically as
# ``gate_status.is_pass`` returning False, which counts ``completed``/
# ``approve`` as a pass): ``reason_detail`` carries an actual
# cause ("codex binary not found in PATH", "Subprocess exited with code 1"),
# ``reason`` carries a CLASSIFICATION ("provider_not_installed",
# "dispatch_error", "exit_nonzero"), and ``residual_risk``/``summary`` carry
# prose that only looks like a cause. Only ``reason_detail`` is in the chain.
#
# The lane-log lift (OI-1452) does NOT reach the cause through
# ``residual_risk`` on the derivation path: when the lift found a real
# marker it stamps ``failure_reason`` directly in the report frontmatter
# (governance_emit), so the ``existing`` shortcut below wins before this
# tuple is ever walked. A record that reaches this walk with only
# ``residual_risk``/``reason``/``summary`` populated is a record whose cause
# was NOT established -- and "" is the honest value for that, not a
# best-effort summary lifted from a field that merely sounds like one.
_FAILURE_REASON_SOURCES = ("reason_detail",)


def derive_failure_reason(payload: Dict[str, Any]) -> str:
    """The canonical cause, or "" when the cause was not established.

    ``failure_reason`` is the field a generic reader queries, established by
    OI-1415 for phantom_guard and pr_enforcement. It carries a CAUSE, never a
    category, a summary, or a placeholder. Three states, each with its own
    meaning (OI-1453, measured 2026-08-30):

    - a PASS -> "". A pass has no failure to explain; stamping one would make
      the field's presence meaningless as a signal.
    - a non-pass WITH an established cause -> the cause text. Lifted from the
      lane-log stamp (``existing``), from ``blocking_findings`` when a gate
      ran to completion and failed on what it found, or from ``reason_detail``
      when a lane filed the cause there.
    - a non-pass where the cause was NOT established -> "". This is a valid
      third state, not a defect: the record honestly says "not a pass, and we
      could not say why". A check that treats this third state as a violation
      forces placeholders back into the field -- every gate would fill it with
      something to pass the check, and the field would stop meaning anything.

    What this function deliberately does NOT consult: ``reason`` (a
    classification such as "dispatch_error"), ``residual_risk`` and
    ``summary`` (prose that resembles a cause but is not one), and the
    terminal fallbacks ``f"status: {status}"`` / ``"unspecified"`` (a
    placeholder invented to satisfy a presence check). Lifting any of those
    into the canonical field is precisely the bug OI-1453 measured: on the
    real PR #1677 outage record, ``reason="dispatch_error"`` won and a
    category landed where a cause belongs.
    """
    from gate_status import is_pass  # noqa: PLC0415

    existing = str(payload.get("failure_reason") or "").strip()
    if existing:
        return existing
    passed, _ = is_pass(payload)
    if passed:
        return ""

    blocking = payload.get("blocking_findings")
    if isinstance(blocking, list) and blocking:
        first = blocking[0] if isinstance(blocking[0], dict) else {}
        detail = str(
            first.get("message") or first.get("title") or first.get("description") or ""
        ).strip()
        head = f"{len(blocking)} blocking finding(s)"
        return f"{head}: {detail}" if detail else head

    for field in _FAILURE_REASON_SOURCES:
        value = str(payload.get(field) or "").strip()
        if value:
            return value
    # Cause not established -> honest "", not an invented placeholder.
    return ""


def _write_result_atomic(result_path: Path, payload: Dict[str, Any]) -> None:
    """Write one result record, stamping the canonical failure reason first.

    Every production writer of a ``review_gates/results/`` record reaches disk
    through here -- the guarded entry points both call it, and the OI-1472
    table lists no other. Deriving ``failure_reason`` at this one point is what
    makes "every gate fills it" a property of the code rather than a rule six
    lanes have to remember separately, which is how it came to be 1-in-470
    (OI-1453).

    The payload is stamped in place so the record the caller holds is the
    record on disk. A caller comparing its own dict against the file would
    otherwise find a field it never set. Stamping only fires when the
    derivation produced a cause: a pass leaves the field absent, and a
    non-pass whose cause was not established leaves the field at whatever the
    caller already set (often "" -- the honest third state, see
    :func:`derive_failure_reason`).

    Callers must already hold :func:`atomic_io.slot_lock` for ``result_path``
    — both guarded entry points below do. This is the write half of that
    critical section, not a standalone atomic write: on its own it guarantees
    only that a reader never sees a partial record.

    Until OI-1486 this derived its scratch file as
    ``result_path.with_suffix(".json.tmp")``: one name for every concurrent
    writer of the slot, because the name came from the destination and
    nothing else. Two writers then shared one scratch file — the second
    overwrote the first's bytes, the first renamed those bytes into place
    while reporting its own payload as landed, and the second renamed a path
    the first had already consumed and died on FileNotFoundError. The record
    on disk matched neither writer's account of what it had written.
    ``atomic_io`` gives each writer its own ``mkstemp`` scratch file.
    """
    reason = derive_failure_reason(payload)
    if reason:
        payload["failure_reason"] = reason
    atomic_write_json(result_path, payload)


def annotate_refused_write(
    payload_on_disk: Dict[str, Any],
    attempted: Dict[str, Any],
) -> Dict[str, Any]:
    """Mark a returned record as one THIS call did not write (OI-1488).

    :func:`write_result_guarded` reports the true on-disk state when it
    refuses, and that stays: a caller has to be able to see that its write did
    not land (OI-1469/OI-1470). What was missing is any sign that the record it
    got back is about something else.

    Measured on PR #1705: a request for a verdict on ``1425faa1`` came back
    with the complete record of ``109181d2`` — findings, duration,
    ``recorded_at``, every field populated. Nothing marked it as another
    commit's. That instance was conservative because the preserved verdict was
    a FAIL; the mechanism is symmetric, and a preserved PASS reads as a clean
    review of code that is no longer there.

    This annotation is the signal, not the protection. The protection is the
    sha binding in ``gate_executor._execute_requested_gates``: a flag only
    helps a caller that reads it, and the harm here happens in a caller that
    reads ``status`` and ``contract_hash``.
    """
    annotated = dict(payload_on_disk)
    annotated["write_refused"] = True
    annotated["attempted_status"] = attempted.get("status", "")
    annotated["attempted_commit_sha"] = attempted.get("commit_sha", "")
    return annotated


def _state_dir_from_result_path(result_path: Path) -> Optional[Path]:
    """Best-effort state dir for the write-refusal audit trail (OI-1750).

    Every production result path is ``<state_dir>/review_gates/results/...``
    — every writer in the tree builds it that way (checked across
    gate_runner.py, kimi_gate.py, glm_gate.py, gate_reanchor_cli.py,
    gate_executor.py, review_gate_manager.py, 2026-09-17). Walking up for the
    ``review_gates`` segment and returning its parent needs no new parameter
    threaded through the dozen call sites that already build ``result_path``
    this way, and it is a self-validating derivation rather than a fixed
    parent-hop count: a path that never passes through ``review_gates`` (an
    ad-hoc test fixture writing straight into ``tmp_path``, e.g.
    ``tests/test_gate_recorder_overwrite_guard.py``'s
    ``TestRecordTerminalResultOverwriteGuard``) has no state dir to log into
    and gets None back, rather than a guess that would land the audit file in
    some unrelated ancestor of that fixture's tmp_path.
    """
    for parent in result_path.parents:
        if parent.name == "review_gates":
            return parent.parent
    return None


def _audit_write_refusal(
    result_path: Path,
    gate: str,
    pr_ref: str,
    attempted: Dict[str, Any],
    *,
    reason_detail: Optional[str] = None,
) -> None:
    """Land a durable trace of a write the overwrite guard refused (OI-1750).

    The guard (:func:`_check_overwrite_guard`) is correct and untouched here
    — it is not what was missing. What was missing is that its refusal left
    no durable trace: a caller routed through :func:`write_result_guarded`
    only got an in-memory ``write_refused`` flag
    (:func:`annotate_refused_write`), and a caller of
    :func:`record_terminal_result` only saw the raised
    :class:`ResultOverwriteRefused` — both live only in that run's own
    stdout/return value. Measured on PR #1852: a re-gate of kimi_gate whose
    write was refused left ZERO lines in ``gate_execution_audit.ndjson``, and
    a reader of that ledger saw only the earlier run's
    ``kimi_gate execution completed successfully``, with nothing marking that
    a later write had bounced off it.

    Reuses :func:`write_skip_rationale` (GATE-9) — the ledger's one
    skip-rationale writer — rather than adding a second writer or a second
    file for the same event type. ``reason_detail`` replaces the guard's text
    for a refusal with another cause (``gate_outcome.ReceiptPendingRefused``).
    """
    state_dir = _state_dir_from_result_path(result_path)
    if state_dir is None:
        return
    write_skip_rationale(
        state_dir, gate,
        pr_id=pr_ref,
        reason="gate_result_write_refused",
        reason_detail=reason_detail or (
            f"overwrite guard refused a status={attempted.get('status', '')!r} "
            "write: an existing decided, evidenced verdict for this head would "
            "have been downgraded"
        ),
        commit_sha=attempted.get("commit_sha", "") or "",
    )


def publish_forge_check_run(
    payload: Dict[str, Any], *, gate: str, result_path: Path
) -> None:
    """Publish the just-written result as GitHub check-runs (Golf B, B2b).

    TWO of them, in this order: ``vnx-gate/<gate>`` from this record, then
    ``vnx-gate/review`` for the same head (:func:`publish_forge_review_summary`,
    which carries the reasoning for the second one). The per-gate check goes
    first and settles on its own merits; the summary is a separate call with a
    separate failure handler, so it can never hold back or undo the
    publication above it.

    Called AFTER the atomic write has landed and after the slot lock is
    released, and NEVER able to change the outcome of that write. A gate run
    exists to record a verdict; publishing that verdict to the forge is a
    consequence of the record, never a condition for it. So every failure here
    — a locked keychain, an App that was never registered, a GitHub 500 — is
    logged with the command that repairs it and then swallowed. The record on
    disk is already the truth; the check-run is a copy of it, and a missing
    copy is repaired by :data:`forge_check_run.RECOVERY_COMMAND_TEMPLATE`,
    not by failing the gate run that produced the evidence.

    The publisher is imported lazily and inside the ``try``. It reaches
    ``closure_verifier`` (for the merge door's own invariant chain) and
    therefore a long import tail; loading that on every ``import
    gate_recorder`` would tax every gate run for a side effect most of them do
    not reach. Inside the ``try`` because an ImportError is exactly as
    non-fatal here as a keychain failure.

    ``forge_gate_publisher``, not ``forge_check_run``: the first is the policy
    layer that decides which conclusion a record earns, the second is the bare
    transport it calls. Reaching past it into the client from here would put
    that decision in two places.

    Two identity fields decide whether there is anything to publish at all,
    and both come from the payload that was just written rather than from any
    ambient lookup: ``pr_number`` (the check-run needs a PR) and
    ``commit_sha`` (branch protection matches a check-run to ONE commit; a
    record with no head belongs to no head, and falling back to the local
    ``git rev-parse HEAD`` would attach the verdict to whatever the process
    cwd happened to be — OI-1307).

    ``result_path`` is the third, and it is passed for exactly the same reason
    as the other two. The publisher can resolve a record itself, from
    ``${VNX_STATE_DIR}/review_gates/results``; handing it the path this call
    just wrote is what makes it publish THIS record instead of whatever that
    store holds for the same PR and gate. The two are not the same file
    whenever the writer used a non-default store — which in this project is
    every gate run, since they all run with
    ``VNX_DATA_DIR=~/.vnx-data/<project-id>``. A re-resolved lookup could therefore
    publish a stale ``success`` over a verdict that had just failed: a
    false-positive gate closure produced by the publication of a record nobody
    asked for. A path that does not exist is refused loudly by the publisher
    and logged here, never quietly replaced by the store's copy.
    """
    pr_number = payload.get("pr_number")
    head_sha = (payload.get("commit_sha") or "").strip()
    if not isinstance(pr_number, int) or isinstance(pr_number, bool) or not head_sha:
        logger.debug(
            "gate_recorder: no forge check-run for gate=%s — pr_number=%r head_sha=%r "
            "(a record without both cannot be attached to a commit on a PR)",
            gate, pr_number, head_sha,
        )
        return

    app_not_registered = False
    try:
        from forge_gate_publisher import (  # noqa: PLC0415
            RECOVERY_COMMAND_TEMPLATE, ForgeAppConfigError, publish_for_record,
        )

        publish_for_record(pr_number, gate, head_sha, record_path=result_path)
    # vnx-broad-except: this hook may not be able to fail a gate run, and the
    # publisher's failure surface is open-ended by nature (keychain, JWT,
    # DNS, GitHub, YAML, a lazy import). Narrowing it to the Forge exception
    # tree would let anything outside that tree take down a write that has
    # already succeeded. Nothing is silent: every branch logs with the repair
    # command.
    except Exception as exc:  # noqa: BLE001
        try:
            recovery = RECOVERY_COMMAND_TEMPLATE.format(pr=pr_number, gate=gate)
            app_not_registered = isinstance(exc, ForgeAppConfigError)
        except NameError:
            # The import itself is what failed.
            recovery = (
                f"python3 scripts/lib/forge_gate_publisher.py publish --pr {pr_number} "
                f"--gate {gate}"
            )
            app_not_registered = False
        if app_not_registered:
            # The expected state until the operator has registered the App and
            # filled app_id in scripts/forge/branch_protection.yaml (runbook
            # §1/§3). A pending operator step is not a malfunction, and logging
            # it as one on every single gate write would train the reader to
            # ignore this line — which is the line that has to be believed on
            # the day the keychain really is locked.
            logger.info(
                "gate_recorder: geen check-run gepubliceerd voor gate=%s pr=%s — de "
                "vnx-gate App is nog niet geregistreerd (%s). Operator-stap uit het "
                "runbook; daarna: %s",
                gate, pr_number, exc, recovery,
            )
        else:
            logger.warning(
                "gate_recorder: check-run PUBLICATIE MISLUKT voor gate=%s pr=%s head=%s — "
                "%s: %s. Het resultaat op schijf is ongewijzigd en blijft geldig; "
                "herstel met: %s",
                gate, pr_number, head_sha[:12], type(exc).__name__, exc, recovery,
            )

    if app_not_registered:
        # No App means no publication of ANY kind, so attempting the summary
        # would only reprint the line above under a second name — on every
        # gate write, for as long as the operator step stays open.
        return
    publish_forge_review_summary(
        payload, pr_number=pr_number, head_sha=head_sha, result_path=result_path
    )


def publish_forge_review_summary(
    payload: Dict[str, Any], *, pr_number: int, head_sha: str, result_path: Path
) -> None:
    """Publish ``vnx-gate/review`` for the head this record was written against.

    The second half of the recorder's publication, and the half branch
    protection actually requires. OP-B3 moved ``vnx-gate/review`` out of
    ``pending_checks`` into ``required_status_checks.checks``, and until this
    hook existed its only producer in the tree was the ``review`` CLI
    subcommand — one hand-run command, per PR head, forever. What publishes
    automatically (``vnx-gate/<gate>``, :func:`publish_forge_check_run`) is
    required by nothing; what is required had no automatic producer at all.

    **Second, and separate.** The per-gate publication runs first and settles
    on its own merits; this is a distinct call with a distinct failure handler,
    so a 500 here can neither undo a check-run that already went out nor fail
    the gate run that produced the evidence. The record on disk is the truth in
    both directions — a missing summary is repaired by
    :data:`forge_gate_publisher.REVIEW_RECOVERY_COMMAND_TEMPLATE`, never by
    failing the write.

    **The head is the recorded one, never "the PR's current head".** Same
    binding as the per-gate check and for the same reason: branch protection
    matches a check-run to ONE commit. A push after the gate ran gets no check
    and blocks — which is the OP-B3 rule working (FORGE_GATE.md §6), not a gap
    to paper over by re-resolving the head.

    **What is handed through, and what deliberately is not.** ``results_dir``
    is the directory of the record just written, so the summary reads the same
    store the merge door will read — every gate run in this project writes to
    ``VNX_DATA_DIR=~/.vnx-data/<project-id>``, and the publisher's own default store
    is a different place (the OI-1307-adjacent reason
    :func:`publish_forge_check_run` passes ``record_path``). ``branch`` comes
    from the record's own stamped field (:func:`stamp_request_identity`), which
    scopes the door lookup exactly as the merge door scopes it; absent, it is
    omitted rather than guessed, and the verdict then falls back to the
    publisher's own wider scope. ``project_id`` and ``project_root`` are NOT
    passed, and not because the recorder is blind to them: the publisher derives
    the target repo from the store ``results_dir`` belongs to (results dir ->
    state dir -> project id -> the checkout registered for it ->
    its origin), the same store the record was written to. A root taken from
    ``__file__`` would name the ENGINE's checkout (the central install, or a
    dispatch worktree), a different repo from the project's; a store that cannot
    be attributed to a project is refused there and logged below with the repair.

    The record's ``override_b3.reason`` IS passed, as the summary's
    ``b3_override`` (RG-2): the required check has to say why it is green past
    the cap, or branch protection keeps blocking the merge the door approved
    (OI-2143). Only a stamped object is read; anything else is no reason.
    """
    try:
        from forge_gate_publisher import (  # noqa: PLC0415
            REVIEW_RECOVERY_COMMAND_TEMPLATE, publish_review_summary,
        )

        override = payload.get("override_b3")
        b3_override = str(override.get("reason") or "") if isinstance(override, dict) else ""
        publish_review_summary(
            pr_number,
            head_sha,
            results_dir=result_path.parent,
            branch=(payload.get("branch") or "").strip() or None,
            b3_override=b3_override,
        )
    # vnx-broad-except: same rule as the per-gate publication one call above —
    # this hook may not be able to fail a gate run, and the publisher's failure
    # surface is open-ended by nature (keychain, JWT, DNS, GitHub, YAML, a lazy
    # import). Narrowing it to the Forge exception tree would let anything
    # outside that tree take down a write that has already succeeded. Nothing
    # is silent: the branch below logs with the repair command.
    except Exception as exc:  # noqa: BLE001
        try:
            recovery = REVIEW_RECOVERY_COMMAND_TEMPLATE.format(pr=pr_number)
        except NameError:
            # The import itself is what failed.
            recovery = f"python3 scripts/lib/forge_gate_publisher.py review --pr {pr_number}"
        logger.warning(
            "gate_recorder: SAMENVATTENDE CHECK vnx-gate/review NIET GEPUBLICEERD voor "
            "pr=%s head=%s — %s: %s. Het resultaat op schijf is ongewijzigd en blijft "
            "geldig, en de per-poort-check is hier niet door geraakt; deze PR blijft "
            "onmergebaar tot de check er staat. Herstel met: %s",
            pr_number, head_sha[:12], type(exc).__name__, exc, recovery,
        )


def owes_outcome_receipt(payload: Dict[str, Any]) -> bool:
    """Only a decided verdict books a ``review_gate_result`` receipt (ADR-046 §2)."""
    from gate_status import FAIL_STATES, PASS_STATES, canonical_status

    return canonical_status(payload) in (PASS_STATES | FAIL_STATES)


# The receipt's own envelope, set by the emit call itself. A writer's extra
# field under one of these names would collide with it, so it is not booked.
_RECEIPT_ENVELOPE_KEYS = frozenset({
    "event_type", "receipt_kind", "status", "terminal", "source", "timestamp", "receipts_file", "lock_timeout",
})


def _gate_review_verification(passed: bool, blocking_count: int, pr_ref: str) -> Dict[str, Any]:
    """The outcome receipt's ``verification``: one review run, and a fail counts at least one failure."""
    tests_passed, tests_failed = (1, 0) if passed else (0, max(1, blocking_count))
    return {
        "method": "gate_review",
        "tests_run": 1,
        "tests_passed": tests_passed,
        "tests_failed": tests_failed,
        "command": None,
        "pr_ref": pr_ref,
        "push_verified": None,
        "spec_deviation": None,
    }


def _emit_terminal_result_receipt(
    payload: Dict[str, Any],
    *,
    gate: str,
    pr_ref: str,
    lock_timeout: Optional[float] = None,
    raise_on_failure: bool = False,
    extra_fields: Optional[Mapping[str, Any]] = None,
    book_undecided: bool = False,
) -> None:
    """Emit the RESULT receipt for a decided gate verdict (OI-1702/OI-1703).

    The request-time writers (gate_request_handler) book a ``review_gate``
    receipt when the gate is REQUESTED, so every gate receipt in the ledger
    describes a request: 753 investigate, 22 reject, 0 accept. The result
    writers never booked a second receipt for the OUTCOME, so 456 decided
    results (237 completed + 219 pass) were invisible to the ledger, and the
    provider/model the result files already carried never reached it either.
    This emits that missing receipt at the moment the verdict lands on disk.

    Called ONLY after the write has landed (both call sites gate on that) and
    outside the slot lock. A receipt append is a consequence of the record,
    never a condition for it: a failure here must not undo or fail a verdict
    that is already on disk, so it is logged and swallowed — the same
    discipline as :func:`publish_forge_check_run`. The exception is
    :func:`gate_outcome.commit_gate_outcome` (GE-4a): it calls this under the
    slot lock with ``raise_on_failure`` and a bounded ``lock_timeout``, and
    turns a raised failure into ``receipt_pending`` on the record (ADR-046 §3).

    The receipt ``status`` is mapped onto the receipt's own verdict
    vocabulary: ``gate_status`` speaks PASS/FAIL literals while
    ``compute_verdict`` accepts ``SUCCESS_STATUSES`` and rejects
    ``HARD_FAILURE_STATUSES``. A bare ``pass``/``fail`` sits in NEITHER set
    and would book ``investigate`` — exactly the 753-investigate residue this
    fixes. Decidedness is :func:`gate_status.is_pass`, not the raw status
    literal: a ``completed`` record WITH blocking findings is a fail, and
    booking it as ``completed`` would mint an accept receipt for a rejected
    PR.

    ``provider``/``model`` come from the payload the writer already holds and
    read ``unknown`` when absent — never derived from the gate name.

    ``extra_fields`` (GE-4c-1) are a writer's own receipt fields, read off the
    record by ``commit_gate_outcome``: gate_result_parser's findings, summary,
    residual risk and the claude_github head off its request. They fill keys
    this function left unset and never replace one, so ``status``,
    ``gate_status``, the record's head and ``attempt_seq`` stay its own.

    ``book_undecided`` is GE-8's one opt-in: the orphan cleanup books an
    ``unavailable`` record and its receipt in the same commit, so the ledger
    shows that the request ended. It is off for every other caller, which keeps
    ADR-046 §1 intact (an outage is absence, not a vote). Such a receipt
    carries the record's own status rather than ``failed``: a receipt reads for
    a rejection otherwise, which is exactly what ADR-037 forbids.
    """
    if not owes_outcome_receipt(payload) and not book_undecided:
        # not_executable / unavailable / in-flight: not a decided verdict, so
        # there is no outcome receipt to book.
        return
    receipt_status, fields = _outcome_receipt_fields(
        payload, gate=gate, pr_ref=pr_ref, extra_fields=extra_fields, book_undecided=book_undecided,
    )
    try:
        emit_governance_receipt(
            _OUTCOME_RECEIPT_EVENT,
            status=receipt_status,
            lock_timeout=lock_timeout,
            **_OUTCOME_RECEIPT_ENVELOPE,
            **fields,
        )
    # vnx-broad-except: the verdict is already on disk and this hook may not
    # be able to fail the gate run that produced it. The receipt-append
    # failure surface is open-ended (store resolution, lock contention, a lazy
    # import); narrowing it would let anything outside that surface take down
    # a write that has already succeeded. Nothing is silent: the branch below
    # logs with the gate and pr_ref so the missing outcome stays visible.
    except Exception as exc:
        if raise_on_failure:
            raise
        logger.warning(
            "gate_recorder: review_gate_result receipt NOT emitted for "
            "gate=%s pr_ref=%s — %s: %s. The result on disk is unchanged; "
            "the ledger is missing this outcome until a repair path emits it.",
            gate, pr_ref, type(exc).__name__, exc,
        )


# The envelope _emit_terminal_result_receipt hands emit_governance_receipt;
# outcome_receipt_identity reads the same values, so the two cannot drift.
_OUTCOME_RECEIPT_EVENT = "review_gate_result"
_OUTCOME_RECEIPT_ENVELOPE: Dict[str, str] = {"receipt_kind": "review_gate", "terminal": "T0", "source": "vnx_governance"}


_PROFILE_RECEIPT_KEYS = ("profile", "profile_source", "profile_error")


def _profile_receipt_fields(payload: Dict[str, Any]) -> Dict[str, Any]:
    """The gate profile of the request, stamped on the result receipt (gate-profiel P6, B8/B15).

    Read from the payload top level, else from its ``review_seats`` record (the request's
    seat record carries them). Only a non-empty text is stamped: a payload from before P6
    writes no key, so the receipt reads as unknown, never as ``standard``. Additive, outside
    the envelope and the hash path.
    """
    seat_record = payload.get("review_seats")
    sources = (payload, seat_record if isinstance(seat_record, dict) else {})
    stamped: Dict[str, Any] = {}
    for key in _PROFILE_RECEIPT_KEYS:
        for source in sources:
            value = source.get(key)
            if isinstance(value, str) and value.strip():
                stamped[key] = value
                break
    return stamped


def _outcome_receipt_fields(
    payload: Dict[str, Any], *, gate: str, pr_ref: str, extra_fields: Optional[Mapping[str, Any]],
    book_undecided: bool = False, read_ledger: bool = True,
) -> Tuple[str, Dict[str, Any]]:
    """The receipt ``status`` and fields a decided ``payload`` books; the caller checked it owes one.

    ``book_undecided`` (GE-8, off by default) is the orphan cleanup's opt-in: an
    ``unavailable`` record's receipt keeps that status instead of reading as
    ``failed``, so the verdict rule books ``investigate`` — never a rejection.

    OI-2476: a decided receipt also carries the counts of THIS verdict's own
    report (``warning_count``, ``prescan_notice_count``). A count that cannot
    be read is not booked at all: an absent field is unknown, and a zero would
    claim the reviewer wrote no warning.
    """
    from gate_status import canonical_status, is_pass

    status = canonical_status(payload)
    if book_undecided and not owes_outcome_receipt(payload):
        receipt_status, passed = status or "unavailable", False
    else:
        passed, _reason = is_pass(payload)
        receipt_status = "completed" if passed else "failed"
    blocking = payload.get("blocking_findings") or []
    blocking_count = len(blocking) if isinstance(blocking, list) else 0

    fields: Dict[str, Any] = {
        "gate": gate,
        "gate_status": status,
        "contract_hash": (payload.get("contract_hash") or "").strip(),
        "report_path": (payload.get("report_path") or "").strip(),
        "blocking_count": blocking_count,
        "verification": _gate_review_verification(passed, blocking_count, pr_ref),
    }
    for key in ("pr_id", "final_prompt_sha256", "seat", "takeover_from"):
        value = str(payload.get(key) or "").strip()
        if value:
            fields[key] = value
    fields.update(_profile_receipt_fields(payload))
    # R1: the head the verdict is about, and an applied --override-b3 with its
    # reason, so the audit copy carries both. The head is stamped under both
    # names: ``commit_sha`` is the field ADR-045 point 4 names and the one the
    # idempotency key reads (so the same PR on two heads can never dedupe into
    # one receipt), ``head_sha`` stays as the alias the round ledger reads. A
    # result that names no head gets neither key — an empty string is not a
    # commit and must not be booked as one.
    head_sha = str(payload.get("commit_sha") or "").strip()
    if head_sha:
        fields["commit_sha"] = head_sha
        fields["head_sha"] = head_sha
    if isinstance(payload.get("override_b3"), dict):
        fields["override_b3"] = payload["override_b3"]
    # ``attempt_seq`` names the attempt this receipt books (ADR-046 §3), also
    # when a later commit books it for a record that still owed it.
    for key in ("pr_number", "attempt_seq"):
        value = payload.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            fields[key] = value
    # OI-2476: the two counts of THIS verdict, read from the report it names.
    # Unknown is not booked at all -- an absent field reads as unknown, and a
    # zero here would say the reviewer wrote no warning when nobody could tell.
    counts = counts_for_payload(payload)
    if counts is not None:
        fields["warning_count"] = counts.warnings
        fields["prescan_notice_count"] = counts.notices
    for key, value in (extra_fields or {}).items():
        if key not in _RECEIPT_ENVELOPE_KEYS:
            fields.setdefault(key, value)
    dispatch_id = str(payload.get("dispatch_id") or fields.pop("dispatch_id", ""))
    fields.update(gate_block(payload, dispatch_id=dispatch_id, reviewed_dispatch=payload.get(REVIEWED_DISPATCH),
                             read_ledger=read_ledger))
    return receipt_status, fields


def outcome_receipt_identity(
    payload: Dict[str, Any], *, gate: str, pr_ref: str, extra_fields: Optional[Mapping[str, Any]] = None,
) -> Tuple[str, str]:
    """The identities the receipt append dedupes this decided record's receipt on: ``(key, outcome_id)``.

    Computed by the append's own functions on the receipt
    :func:`_emit_terminal_result_receipt` hands it: the short-window
    idempotency key over ``IDEMPOTENCY_FIELDS`` (``status`` and ``commit_sha``
    included), and the durable outcome id of ADR-038, which the append only
    enforces for a receipt that names a dispatch (``""`` for one that does
    not). The receipt is built without its append time. The key reads that
    time only for a receipt with no dispatch_id, task_id or report_path, and
    without it reads the receipt's whole content: two such receipts are then
    one identity only when every field is equal.
    """
    from append_receipt_internals.idempotency import _compute_idempotency_key
    from append_receipt_internals.outcome_identity import compute_outcome_id, has_outcome_identity

    receipt_status, fields = _outcome_receipt_fields(payload, gate=gate, pr_ref=pr_ref, extra_fields=extra_fields,
                                                     read_ledger=False)  # the key of a line with a dispatch id skips it
    receipt = {"event_type": _OUTCOME_RECEIPT_EVENT, "status": receipt_status, **_OUTCOME_RECEIPT_ENVELOPE, **fields}
    outcome_id = compute_outcome_id(receipt) if has_outcome_identity(receipt) else ""
    return _compute_idempotency_key(receipt, _OUTCOME_RECEIPT_EVENT), outcome_id


# Failure reasons whose ``reason_detail`` is the provider's own text about why
# no verdict came back, and so may say the quota is spent or the key refused.
# Same population as the write-time quota reclassification, plus the reason it
# produces.
_REACHABILITY_TEXT_REASONS: frozenset = _CAUSE_AGNOSTIC_FAILURE_REASONS | {QUOTA_REFUSAL_REASON}


def _payload_epoch(payload: Dict[str, Any]) -> Optional[float]:
    """When the record says its outcome happened, as epoch seconds, else None.

    A rewrite of an existing record (a takeover annotation) must carry the
    original time, never the time of the rewrite: otherwise re-annotating a
    quota refusal would refresh its age and pin the seat out for another window.
    """
    for key in ("recorded_at", "completed_at", "killed_at"):
        value = payload.get(key)
        if not isinstance(value, str) or not value.strip():
            continue
        text = value.strip()
        try:
            parsed = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    return None


def _feed_provider_reachability(payload: Dict[str, Any], *, gate: str, result_path: Path) -> None:
    """Book a landed gate result as an outcome of a real call to the gate's provider.

    A decided verdict with its evidence trail says the provider answered. An
    ``unavailable`` record whose own failure text names a quota, balance or
    credential refusal says it did not. Everything else (a timeout, a crash, a
    runner that never started) says nothing about reachability and writes
    nothing. Only ``reason_detail`` is read, never ``failure_reason``: that one
    is the takeover annotation and carries the text of the gate this seat was
    handed over FROM (see :func:`is_quota_refusal_text`).

    Best-effort and last: the record is already on disk, and bookkeeping about
    it can never fail or undo it.
    """
    from gate_status import (
        PARTIAL_REVIEW_STATES, canonical_status, has_complete_evidence,
    )

    provider = resolve_gate_provider(gate)
    state_dir = _state_dir_from_result_path(result_path)
    if provider is None or state_dir is None or not provider_reachability.is_valid_provider_key(provider[1]):
        return
    key = provider[1]
    source = f"gate_result:{gate}"
    measured_at = _payload_epoch(payload)
    status = canonical_status(payload)
    if has_complete_evidence(payload) or status in PARTIAL_REVIEW_STATES:
        provider_reachability.record_success(key, source=source, state_dir=state_dir, measured_at=measured_at)
    elif status == "unavailable" and payload.get("reason") in _REACHABILITY_TEXT_REASONS:
        provider_reachability.record_failure(
            key, str(payload.get("reason_detail") or ""), source=source,
            state_dir=state_dir, measured_at=measured_at,
        )


def _archive_finished_gate_bundle(payload: Dict[str, Any], *, gate: str, result_path: Path) -> None:
    """Move the gate's own prompt bundle out of ``dispatches/pending/`` once its run is booked.

    A harness-lane gate run leaves ``pending/<gate-eigen id>/final_prompt.md``
    behind (written by provider_dispatch), and nothing moved it on: 3.368 such
    directories stood in one store on 28-09. The run is finished the moment its
    result is booked, landed or refused by the overwrite guard alike, so every
    result writer calls this after its write attempt.

    A run that reached a verdict (pass, fail, partial review) archives to
    ``completed/``; anything else (``unavailable``, ``not_executable``) to
    ``failed/``. An in-flight record archives nothing. Only a gate-eigen
    dispatch-id counts: a path_binary gate carries the builder's id by design,
    and ``pending/<builder id>`` is the builder's staged bundle.

    Called after the sha has been read: gate_artifacts pins
    ``final_prompt_sha256`` before it writes, and
    :func:`final_prompt_integrity.final_prompt_sha_for_dispatch` reads
    ``completed/`` and ``failed/`` too, so a later reader still finds it.
    """
    from final_prompt_integrity import GATE_BUNDLE_OUTCOMES, gate_bundle_outcome
    from gate_status import canonical_status

    dispatch_id = str(payload.get("dispatch_id") or "")
    if not is_gate_eigen_dispatch_id(gate, dispatch_id):
        return
    outcome = gate_bundle_outcome(canonical_status(payload))
    if outcome not in GATE_BUNDLE_OUTCOMES:
        return
    state_dir = _state_dir_from_result_path(result_path)
    if state_dir is None:
        return
    try:
        from final_prompt_integrity import archive_gate_bundle

        archive_gate_bundle(dispatch_id, state_dir.parent, outcome)
    # vnx-broad-except: the result is already on disk; a bundle that could not
    # be moved stays in pending/ where dispatch_cleanup reports it, and must
    # never fail the write that booked the verdict.
    except Exception as exc:
        logger.warning(
            "gate_recorder: gate bundle %s for gate=%s not archived — %s: %s",
            dispatch_id, gate, type(exc).__name__, exc,
        )


def write_result_guarded(
    result_path: Path,
    payload: Dict[str, Any],
    *,
    gate: str,
    pr_ref: str,
    audit_refusal: bool = True,
) -> Tuple[Dict[str, Any], bool]:
    """Write a gate result unless it would downgrade an existing terminal one.

    Shared low-level write primitive (OI-1469/OI-1470). Every writer of a
    ``review_gates/results/`` record that is not required to raise on
    refusal (see :func:`record_terminal_result` for the raising variant)
    routes through this, so the overwrite guard applies by construction.

    That sentence was a recommendation until OI-1472 and is now a fact
    about this tree — a claim worth stating only because it is checkable.
    The complete set of production writers, all guarded:

    ==========================================  ==========================
    writer                                      variant
    ==========================================  ==========================
    ``record_terminal_result``                  commit_gate_outcome, raises
    ``record_not_executable``                   commit_gate_outcome
    ``record_failure`` (and its thin wrapper
    ``record_failure_simple``)                  commit_gate_outcome
    ``gate_report_generator``
    ``._write_not_executable_result``           commit_gate_outcome
    ``gate_report_generator``
    ``._write_failure_result``                  commit_gate_outcome
    ``gate_artifacts._write_result_record``     commit_gate_outcome
    ``gate_executor._execute_ci_gate``          commit_gate_outcome; a
                                                running snapshot via this
    ``gate_result_parser``
    ``.record_claude_github_result``            commit_gate_outcome, raises
    ``gate_result_parser``
    ``._validate_and_persist_result``           commit_gate_outcome, raises;
                                                a queued record via this
    ``gate_request_handler``
    ``._persist_claude_github_files``           via this function
    ``gate_request_handler``
    ``._stamp_takeover_annotations``            annotate_result_guarded
                                                (GE-4c-2: an annotation is
                                                no outcome -- it takes this
                                                lock and this guard without
                                                deciding a status)
    ==========================================  ==========================

    A new writer that calls ``write_text`` on a results path instead is
    outside that table and outside the guard; ``tests/
    test_oi1472_residual_guard_writers.py`` fails when one appears.
    Returns ``(payload_on_disk, written)`` — the new payload and ``True`` on
    success, or the unchanged existing payload and ``False`` when refused.
    On a refusal caused by an unreadable/corrupt existing file (the
    OI-1469/OI-1470 advisory case), there is no parseable existing payload to
    hand back — the caller gets the attempted ``payload`` instead (never the
    internal :data:`_CORRUPT_RESULT` sentinel), which is NOT what is on disk;
    ``written is False`` is what tells the caller the write did not land.

    A refusal also gets a durable line in ``gate_execution_audit.ndjson``
    (:func:`_audit_write_refusal`, OI-1750) — the guard's refusal used to be
    visible only as the in-memory ``write_refused`` flag
    (:func:`annotate_refused_write`), never in the ledger a later reader
    checks. ``audit_refusal=False`` opts out for a caller that already logs
    its own skip-rationale line for every call regardless of this guard's
    outcome — without the opt-out that caller would double-log the SAME
    refused call, once under its own reason and once under this function's
    ``gate_result_write_refused``.

    That opt-out is not one caller's special case. Every PRODUCTION caller
    that unconditionally writes its own skip-rationale line passes
    ``audit_refusal=False``: :func:`record_not_executable` (OI-1707,
    original) and, since the same shape was found in three more places on a
    second review pass of this PR, ``gate_request_handler._mark_gate_unavailable``,
    ``._request_glm`` and ``._request_deepseek`` (OI-1750 second finding).
    ``tests/test_oi1750_tweede_plek_audit_line_count.py`` pins the exact
    audit-line COUNT for all four, not just that a line exists, because
    "a line exists" is what a one-opted-out/three-not state would also
    satisfy. The default stays ``True``: a future caller earns the opt-out
    by also carrying its own skip-rationale write (with ``commit_sha``,
    since that is where the refusal's head now has to live), never by
    assumption.
    """
    with slot_lock(result_path):
        try:
            _check_overwrite_guard(result_path, payload, gate=gate, pr_ref=pr_ref)
            _book_round(result_path, payload, gate=gate)
        except ResultOverwriteRefused:
            if audit_refusal:
                _audit_write_refusal(result_path, gate, pr_ref, payload)
            existing = _read_existing_result(result_path)
            on_disk = existing if isinstance(existing, dict) else {}
            refused = True
        else:
            _write_result_atomic(result_path, payload)
            refused = False
    # A refused write still ends the run it describes, so its bundle moves too.
    _archive_finished_gate_bundle(payload, gate=gate, result_path=result_path)
    if refused:
        return on_disk or payload, False
    # Outside the lock, and only on a write that landed: a refused write left
    # another writer's record standing, so publishing here would describe a
    # write that never happened (the same reason record_failure gates its
    # register emit on ``written``, OI-1469/OI-1470).
    publish_forge_check_run(payload, gate=gate, result_path=result_path)
    _emit_terminal_result_receipt(payload, gate=gate, pr_ref=pr_ref)
    _feed_provider_reachability(payload, gate=gate, result_path=result_path)
    return payload, True


def annotate_result_guarded(
    result_path: Path,
    annotations: Dict[str, Any],
    *,
    gate: str,
    pr_ref: str,
    audit_refusal: bool = True,
) -> Tuple[Dict[str, Any], bool]:
    """Merge ``annotations`` onto the record on the slot under ONE slot lock (GE-4c-2, R11).

    The takeover-annotation writer, deliberately not an outcome writer: what
    it adds is provenance about a record someone else decided
    (``takeover_from``, ``failure_reason``, ``takeover_path``), so it never
    chooses the record's status, never stamps ``attempt_seq`` and never
    refuses one for being in flight -- the three things
    ``commit_gate_outcome`` cannot do here (ADR-046 §1 has no outcome for a
    ``requested`` record or a ci_gate ``running`` snapshot; annotating a
    decided verdict must not invent a second attempt for it).

    It shares the critical section that matters: read, merge and write inside
    ``slot_lock`` behind ``_check_overwrite_guard``, the receipt emitter
    outside it afterwards -- as :func:`write_result_guarded` does. Until
    GE-4c-2 the caller read and merged outside that lock, so a verdict
    landing in the gap was replaced by an annotated copy of the record it
    had superseded. An absent or unreadable record is not annotated:
    ``({}, False)``, no audit line, nothing attempted.
    """
    with slot_lock(result_path):
        existing = _read_existing_result(result_path)
        if not isinstance(existing, dict):
            return {}, False
        merged = {**existing, **annotations}
        try:
            _check_overwrite_guard(result_path, merged, gate=gate, pr_ref=pr_ref)
            _book_round(result_path, merged, gate=gate)
        except ResultOverwriteRefused:
            if audit_refusal:
                _audit_write_refusal(result_path, gate, pr_ref, merged)
            return existing, False
        _write_result_atomic(result_path, merged)
    _archive_finished_gate_bundle(merged, gate=gate, result_path=result_path)
    publish_forge_check_run(merged, gate=gate, result_path=result_path)
    _emit_terminal_result_receipt(merged, gate=gate, pr_ref=pr_ref)
    _feed_provider_reachability(merged, gate=gate, result_path=result_path)
    return merged, True


def record_terminal_result(
    *,
    gate: str,
    pr_id: str,
    result_path: Path,
    payload: Dict[str, Any],
    execution_depth: gate_depth.ExecutionDepth,
) -> Path:
    """Atomically persist a terminal (pass/fail) gate result at an explicit path.

    Single write path for gates outside the built-in review_gate_manager
    pipeline (codex_gate/gemini_review/ci_gate/claude_github_optional
    already enforce contract_hash + report_path at write time via
    gate_result_parser._validate_and_persist_result). A free-form gate like
    kimi_gate had no such enforcement, so nothing stopped a hand-authored
    JSON from landing in review_gates/results/ indistinguishable from a real
    run (OI-1093: three such records surfaced in mission-control's store).
    Refusing to write a terminal result without producer identity closes
    that gap for every future writer that routes through this function.

    The status is one of the four outcomes of ADR-046 (``GateOutcome``): an
    in-flight status (pending/running/queued) is refused with ``ValueError``
    before anything is written, and ``unavailable`` is not terminal, so it is
    not held to this requirement. The write, its receipt and the
    partial-failure contract are :func:`gate_outcome.commit_gate_outcome`'s
    (GE-4a). The caller
    resolves ``result_path`` itself — gate writers use different filename
    conventions (legacy ``pr-N-gate.json`` vs. ``{slug}-gate-contract.json``)
    and this function does not need to know which.

    Also refuses (:class:`ResultOverwriteRefused`, a ``ValueError`` subclass)
    a write that would downgrade an existing decided, evidenced result to a
    less-decided one — see :func:`_check_overwrite_guard`. glm_gate.py and
    kimi_gate.py already catch ``(OSError, ValueError)`` around this call and
    fail loudly rather than silently overwrite (OI-1469/OI-1470).

    ``execution_depth`` has no default (OI-1618): every writer must supply
    the depth it actually measured — agentic
    (:func:`gate_depth.measure_execution_depth`), single-shot
    (:func:`gate_depth.single_shot_depth`), or carried forward from a prior
    record (:func:`gate_depth.from_dict`, used by a re-anchor, which reviewed
    nothing new). A default would be exactly the silent "some investigation
    happened" assumption this parameter exists to remove. A pass/fail verdict
    whose depth is degenerate (:func:`gate_depth.is_degenerate`) is
    reclassified HERE, unconditionally, to ``unavailable``/
    ``gate_execution_degenerate`` — the SAME reclassification
    :func:`gate_artifacts.materialize_artifacts` already applies to the
    codex/gemini lane (OI-1485), lifted to the one place every lane's
    terminal write passes through so a single-shot lane (glm_gate/kimi_gate)
    gets it without reimplementing the check itself. The reclassification
    mutates ``payload`` in place — the same convention
    :func:`_write_result_atomic` already uses for ``failure_reason`` — so a
    caller inspecting its own dict after the call sees the same verdict the
    file carries, never a stale pass/fail the write itself overturned.
    Scoped to :data:`gate_status.PASS_STATES`/:data:`gate_status.FAIL_STATES`
    only: a ``not_executable`` record never ran in the first place, so
    "did it investigate" does not apply to it.
    """
    from gate_status import (  # noqa: PLC0415
        FAIL_STATES, PARTIAL_REVIEW_STATES, PASS_STATES, canonical_status,
        has_producer_identity, is_terminal,
    )
    from gate_outcome import GateOutcome, commit_gate_outcome  # deferred: it imports this module

    # The caller's choice of outcome, before the downgrades below rewrite the record.
    outcome = GateOutcome.from_record(gate, payload, pr_id=pr_id)
    if canonical_status(payload) in (PASS_STATES | FAIL_STATES) and gate_depth.is_degenerate(execution_depth):
        detail = gate_depth.degenerate_detail(execution_depth)
        logger.warning(
            "gate_recorder: REFUSING a degenerate %s verdict pr=%s — %s",
            gate, pr_id, detail,
        )
        payload["status"] = "unavailable"
        payload["reason"] = "gate_execution_degenerate"
        payload["reason_detail"] = detail
        payload["summary"] = (
            f"{gate} UNAVAILABLE (gate_execution_degenerate: {detail}) — NOT a review fail"
        )
        payload["contract_hash"] = ""
        payload["blocking_findings"] = []
    # OI-1851: a pass on a cut diff covers only the part the gate saw;
    # reclassified here because every lane's terminal write passes through.
    # A fail stays a fail. contract_hash/report_path stay: the run happened.
    coverage_gap = gate_depth.coverage_gap(execution_depth)
    if canonical_status(payload) in PASS_STATES and coverage_gap:
        logger.warning(
            "gate_recorder: %s pass on pr=%s covers part of the diff only — %s",
            gate, pr_id, coverage_gap,
        )
        payload["status"] = "partial_review"
        payload["reason"] = "diff_truncated"
        payload["reason_detail"] = coverage_gap
        payload["summary"] = f"{gate} PARTIAL_REVIEW ({coverage_gap}) — NOT a pass"
    payload["execution_depth"] = execution_depth.to_dict()

    if is_terminal(payload) and not has_producer_identity(payload):
        raise ValueError(
            f"{gate} result for pr_id={pr_id!r} has a terminal status "
            f"({payload.get('status')!r}) but no producer identity "
            f"(dispatch_id) — refusing to write unauthenticated gate evidence"
        )
    # OI-1725: a harness-lane gate that signs a decided verdict under a
    # non-gate-eigen dispatch-id (the builder's) would be read back as the
    # builder's own report. Scoped to PASS/FAIL only: a ``not_executable``
    # record never ran, so "which identity did it sign under" does not apply.
    if canonical_status(payload) in (PASS_STATES | FAIL_STATES | PARTIAL_REVIEW_STATES):
        identity_error = gate_dispatch_identity_error(gate, payload.get("dispatch_id"))
        if identity_error:
            raise ValueError(identity_error)
    # The receipt reads the POST-reclassification record: a degenerate
    # pass/fail was rewritten to ``unavailable`` above, so it owes no receipt.
    commit_gate_outcome(
        outcome, results_dir=result_path.parent, result_path=result_path, raise_on_refusal=True,
    )
    return result_path


def record_not_executable(
    *,
    gate: str,
    pr_number: Optional[int],
    pr_id: str,
    reason: str,
    reason_detail: str,
    request_payload: Dict[str, Any],
    requests_dir: Path,
    results_dir: Path,
    state_dir: Path,
) -> Dict[str, Any]:
    """Record not_executable, end its request in the same commit, and write skip-rationale (GATE-4/9).

    The request becomes ``not_executable`` only when the record is admitted
    (GE-4c-1): a refused outcome leaves it, on disk and in ``request_payload``.
    """
    now = utc_now_iso()
    result_payload: Dict[str, Any] = {
        "gate": gate,
        "pr_id": pr_id or (str(pr_number) if pr_number else ""),
        "pr_number": pr_number,
        "status": "not_executable",
        "reason": reason,
        "reason_detail": reason_detail,
        "summary": f"{gate} not executable: {reason_detail}",
        "contract_hash": request_payload.get("contract_hash", ""),
        "report_path": "",
        "blocking_findings": [],
        "advisory_findings": [],
        "required_reruns": [],
        "residual_risk": "Gate evidence not available. Compensating evidence required.",
        "recorded_at": now,
    }
    stamp_request_identity(result_payload, request_payload)

    rf = result_file_path(results_dir, gate, pr_number=pr_number, pr_id=pr_id)
    if rf:
        from gate_outcome import GateOutcome, GateRequest, commit_gate_outcome  # deferred: it imports this module

        # audit_refusal=False: the unconditional write_skip_rationale call
        # below already lands one line for this call whether or not the
        # guard refuses it (OI-1707) — the default audit-on-refusal in
        # commit_gate_outcome would double-log the same refused write.
        outcome = GateOutcome(
            gate=gate, status="not_executable", pr_id=pr_id, pr_number=pr_number, record=result_payload,
        )
        request = GateRequest(
            requests_dir, request_payload, {"reason": reason, "reason_detail": reason_detail, "resolved_at": now},
            # Its own end, named: this request reports the runner's refusal, and a
            # refused write must not turn that diagnosis into ``failed``/``write_refused``
            # (GE-4c step 9, OI-1707). ``not_executable`` is terminal, so the retry
            # still short-circuits instead of re-running the refusal.
            status="not_executable",
        )
        payload_on_disk, written = commit_gate_outcome(
            outcome, results_dir=results_dir, result_path=rf, audit_refusal=False, request=request,
        )
        result_payload = (
            payload_on_disk if written
            else annotate_refused_write(payload_on_disk, result_payload)
        )

    write_skip_rationale(
        state_dir, gate,
        pr_id=pr_id or str(pr_number or ""),
        reason=reason,
        reason_detail=reason_detail,
        commit_sha=request_payload.get("commit_sha", "") or "",
    )
    return result_payload


def _failure_payload(
    *,
    gate: str,
    pr_number: Optional[int],
    pr_id: str,
    result: Dict[str, Any],
    request_payload: Dict[str, Any],
    status: str,
    reason: str,
    reason_detail: str,
    now: str,
    reason_before_classification: str,
    extra: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """The record :func:`record_failure` books, with the caller's ``extra`` merged in."""
    is_execution_failure = status == "unavailable"
    failure_payload: Dict[str, Any] = {
        "gate": gate,
        "pr_id": pr_id or (str(pr_number) if pr_number else ""),
        "pr_number": pr_number,
        "status": status,
        "reason": reason,
        "reason_detail": reason_detail,
        "duration_seconds": result["duration_seconds"],
        "partial_output_lines": result["partial_output_lines"],
        "runner_pid": result["runner_pid"],
        "killed_at": now,
        "summary": (
            f"{gate} UNAVAILABLE (gate did not run — {reason}: {reason_detail}) — NOT a review fail"
            if is_execution_failure
            else f"Gate execution {reason}: {reason_detail}"
        ),
        "contract_hash": request_payload.get("contract_hash", ""),
        "report_path": "",
        "blocking_findings": [],
        "advisory_findings": [],
        "required_reruns": [gate],
        "residual_risk": f"Gate {reason}. Re-run required.",
        "recorded_at": now,
    }
    if reason_before_classification:
        failure_payload["reason_before_classification"] = reason_before_classification
    # OI-2066: the lane deadline a harness-lane run applied, stamped on the
    # request by gate_runner before it dispatched — so a failure record says
    # which deadline the run had, exactly like the success record
    # (gate_artifacts.materialize_artifacts stamps the same field).
    provider = resolve_gate_provider(gate)
    if (
        "timeout_seconds" in request_payload
        and provider is not None and provider[0] == GATE_PROVIDER_HARNESS_LANE
    ):
        failure_payload["timeout_seconds"] = request_payload["timeout_seconds"]
    # OI-2288: the model and effort a codex run was launched with, exactly as
    # the success record carries them.
    stamp_codex_launch(failure_payload, request_payload)
    if extra:
        # Identity and verdict are the record's own. So is the evidence trio:
        # `report_path`, `contract_hash` and `required_reruns` are what
        # gate_status.has_complete_evidence reads to decide whether a terminal
        # record is DECIDED, so a caller able to set them through `extra` could
        # dress a failure record as evidenced without a report existing. The
        # degenerate-run path deliberately passes its report under a separate
        # key (`degenerate_report_path`) for exactly this reason: an
        # `unavailable` record must not claim a report as gate evidence.
        reserved = {
            "status", "reason", "reason_detail", "gate", "pr_id", "pr_number",
            "report_path", "contract_hash", "required_reruns",
            # Derived here from the reason the caller actually passed. A
            # caller able to set it could claim a reclassification that never
            # happened — or hide one that did.
            "reason_before_classification",
        }
        failure_payload.update(
            {k: v for k, v in extra.items() if k not in reserved}
        )
    stamp_request_identity(failure_payload, request_payload)

    return failure_payload


def _book_failure_record(
    failure_payload: Dict[str, Any],
    *,
    gate: str,
    status: str,
    pr_number: Optional[int],
    pr_id: str,
    request_payload: Dict[str, Any],
    requests_dir: Path,
    results_dir: Path,
    now: str,
) -> Tuple[Dict[str, Any], bool]:
    """Commit the failure record, its receipt and its request's end; archive the run's bundle.

    Returns the record as it now stands and whether the write landed. With no
    result path there is nothing to write and the record counts as written.
    The request ends ``status`` (``unavailable`` or ``failed``), the value
    this function booked before GE-4c-1, and only when the record is admitted.
    """
    from gate_outcome import GateOutcome, GateRequest, commit_gate_outcome  # deferred: it imports this module

    rf = result_file_path(results_dir, gate, pr_number=pr_number, pr_id=pr_id)
    if not rf:
        return failure_payload, True
    payload_on_disk, written = commit_gate_outcome(
        GateOutcome.from_record(gate, failure_payload, pr_id=pr_id), results_dir=results_dir, result_path=rf,
        request=GateRequest(requests_dir, request_payload, {"failed_at": now}, status=status),
    )
    failure_payload = (
        payload_on_disk if written
        else annotate_refused_write(payload_on_disk, failure_payload)
    )
    # The failure record carries no dispatch_id of its own; the run's
    # identity lives on the request, so the bundle is named from there.
    _archive_finished_gate_bundle(
        {"status": status, "dispatch_id": request_payload.get("dispatch_id", "")},
        gate=gate, result_path=rf,
    )
    return failure_payload, written


def record_failure(
    *,
    gate: str,
    pr_number: Optional[int],
    pr_id: str,
    result: Dict[str, Any],
    request_payload: Dict[str, Any],
    requests_dir: Path,
    results_dir: Path,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Record a failed gate execution (timeout/stall/error).

    Execution-level failures — reasons in :data:`EXECUTION_FAILURE_REASONS`
    — mean the gate never produced a verdict (crash, timeout, infra error).
    Those are absence of evidence and book ``unavailable`` (OI-1178), never
    ``failed``: a non-execution must not read as a rejected PR. A real
    verdict failure (the gate ran and found a blockade) still books
    ``failed``, but that path flows through
    :func:`gate_artifacts.materialize_artifacts`, not here.

    ``extra`` merges into the record before it is written, for the evidence
    that explains the refusal. A record saying a run was rejected as
    degenerate without the counts behind that word is an assertion the next
    reader cannot check (OI-1485). Reserved keys are not overridable: the
    status and the reason are the record's own, not a caller's to restate.
    """
    now = utc_now_iso()
    reason = result["reason"]
    reason_detail = result["reason_detail"]

    # A quota refusal is booked as a quota refusal (see is_quota_refusal_text).
    # The caller's reason named the mechanics only; the provider named the
    # cause in the text, and a cause outranks a mechanism. The original reason
    # is PRESERVED on the record — this reclassifies, it never destroys: the
    # exit code stays readable both in `reason_before_classification` and
    # verbatim at the head of `reason_detail`.
    reason_before_classification = ""
    if is_quota_refusal_text(reason, reason_detail):
        logger.info(
            "gate_recorder: gate=%s pr=%s booking reason=%r instead of %r — the "
            "failure text carries a provider quota marker, so this is a billing "
            "state and not a defect in the gate or the PR",
            gate, pr_id or pr_number, QUOTA_REFUSAL_REASON, reason,
        )
        reason_before_classification = reason
        reason = QUOTA_REFUSAL_REASON

    is_execution_failure = reason in EXECUTION_FAILURE_REASONS
    status = "unavailable" if is_execution_failure else "failed"

    failure_payload = _failure_payload(
        gate=gate, pr_number=pr_number, pr_id=pr_id, result=result,
        request_payload=request_payload, status=status, reason=reason,
        reason_detail=reason_detail, now=now,
        reason_before_classification=reason_before_classification, extra=extra,
    )
    failure_payload, written = _book_failure_record(
        failure_payload, gate=gate, status=status, pr_number=pr_number, pr_id=pr_id,
        request_payload=request_payload, requests_dir=requests_dir, results_dir=results_dir, now=now,
    )

    # Emit gate_failed for codex_gate only when the gate itself reported a verdict
    # failure (not for infrastructure/execution errors like timeout or stall) AND
    # the write actually landed — a refused write left the prior (real) result
    # standing, so telling the register "gate_failed" would describe a write
    # that never happened (OI-1469/OI-1470).
    if written and gate == "codex_gate" and reason not in EXECUTION_FAILURE_REASONS:
        try:
            from gate_register_emit import emit_codex_gate_to_register
            emit_codex_gate_to_register(
                "gate_failed",
                dispatch_id=request_payload.get("dispatch_id", ""),
                pr_number=pr_number,
                pr_id=pr_id,
                gate=gate,
            )
        except (ImportError, OSError) as e:
            logger.debug("Failed to emit gate register event: %s", e)

    return failure_payload


def record_failure_simple(
    *,
    gate: str,
    pr_number: Optional[int],
    pr_id: str,
    reason: str,
    reason_detail: str,
    request_payload: Dict[str, Any],
    requests_dir: Path,
    results_dir: Path,
) -> Dict[str, Any]:
    """Record a simple failure (artifact materialization errors)."""
    return record_failure(
        gate=gate, pr_number=pr_number, pr_id=pr_id,
        result={
            "reason": reason,
            "reason_detail": reason_detail,
            "duration_seconds": 0.0,
            "partial_output_lines": 0,
            "runner_pid": os.getpid(),
        },
        request_payload=request_payload,
        requests_dir=requests_dir,
        results_dir=results_dir,
    )
