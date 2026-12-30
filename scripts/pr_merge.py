#!/usr/bin/env python3
"""VNX PR merge: merge a PR and emit pr_merged receipt + dispatch register event.

T0 calls this instead of raw ``gh pr merge`` so every merge is captured in the
audit trail (t0_receipts.ndjson + dispatch_register.ndjson).  Without this,
FPY/rework-rate/history have no linkage between merged PRs and receipts.

Merge gate (OI-1216): before merging, the CLI runs a fail-closed check that the
VNX CI workflow has a run with ``conclusion=success`` for exactly the PR head
SHA (see ``_run_ci_gate`` -> ``merge_preflight_ci_check.check_ci_run_for_head``).
A run on an older head does not count, zero runs is a refusal, and any
unverifiable state is a refusal — never a silent pass. ``--override-reason``
skips the check visibly with a mandatory reason.

Review gate (20260816-gate-never-skippable): a second fail-closed check runs
after the CI gate — every required seat of the project's review stack must be
filled by a distinct reviewer with a passing, fully-evidenced result on this
head, and no review peer may carry a blocking finding on it (OI-2058, R5b; see
``_run_review_gate`` -> ``closure_verifier.check_review_gate_for_merge`` ->
``review_seat_evaluation``). Which seats are required follows the risk class of
the head (R3b): the first seat of the stack at low and medium, every seat at
high and critical, the class derived from the PR diff against the PR's own
base (``baseRefName``, never a default) after a fetch and fail-closed to high
(``review_risk_class.merge_head_risk_class``). No flag
lowers it. A refusal names the class, its reason and the required seats, and
so does the merge record. A missing seat, an empty
``contract_hash``/``report_path``, or a verdict contradicting its report is a
refusal. The same ``--override-reason`` valve applies with a mandatory reason.

B3 override (R1, RG-5): the codex seat of a PR at the B3 cap counts only with
an operator override, and that override has two carriers. The documented one
is ``--override-b3 --reason "..."``; next to it this door also reads the env
pair ``VNX_OVERRIDE_B3=1`` with ``VNX_OVERRIDE_B3_REASON="..."``. The flag wins
when both are given, and either carrier without a non-empty reason is refused
with the same message and exit (no silent bypass). The reason and the carrier
that supplied it (``flag`` or ``env``) land in the ``pr_merged`` receipt under
``review_seats.round_ledger.override``.

Merge pinning (OI-1264): the merge is pinned to the exact head the gates
approved. ``_run_ci_gate`` establishes the head SHA, and ``_do_merge`` passes
it as ``gh pr merge --match-head-commit <sha>`` so ``gh`` refuses to merge any
other commit. A push to the branch after the gates ran moves the head, and the
merge is then refused with a "gates must re-run" message instead of silently
merging a commit the gates never saw.

Outcome verification + conditional --auto (OI-1399 / OI-1386): ``gh pr merge
--auto`` exits 0 both when it merges immediately AND when it only *enables*
auto-merge (the actual merge stays pending on required checks/reviews) — the
two are indistinguishable from the exit code alone. ``_do_merge`` therefore
never trusts ``gh``'s exit code as proof of a merge: after a zero exit it
re-queries the PR (``_pr_actually_merged``) and only reports success when
``state == "MERGED"``. Separately, ``--auto`` is now conditional
(``_repo_auto_merge_allowed``): it is only added when the repository actually
has "Allow auto-merge" enabled, so a repo with it disabled takes the plain
``gh pr merge`` path instead of having the merge rejected outright for
requesting a repo feature that is off.

Usage:
    python3 scripts/pr_merge.py --pr 123
    python3 scripts/pr_merge.py --pr 123 --dispatch-id 20260526-gov2-something
    python3 scripts/pr_merge.py --pr 123 --squash          # default merge strategy
    python3 scripts/pr_merge.py --pr 123 --rebase
    python3 scripts/pr_merge.py --pr 123 --merge
    python3 scripts/pr_merge.py --pr 123 --dry-run         # no merge, no write
    python3 scripts/pr_merge.py --pr 123 --override-reason 'gate flaked, re-verified'

contract_invalid gate (Golf B, B7 / OI-1638 gevolg 3): a third fail-closed
check runs after the review gate — the latest DELIVERABLE-OUTCOME receipt on
record for the dispatch must not be ``contract_invalid`` (see
``contract_invalid_ledger.is_deliverable_acceptable``): a dispatch whose
deliverable never satisfied the report-body contract must not be silently
closed by a merge. "Outcome receipt", not "latest receipt": the review gate
writes ``review_gate_request`` on the same dispatch_id between the worker's
report and the merge, and judging the plain latest therefore read the gate
request instead of the deliverable — measured 07-09, that masked all 8
dispatch-ids in the live ledger that merged over a contract_invalid receipt.
An unreadable ledger is a refusal with its cause, never an empty read.
An empty ``--dispatch-id`` is resolved from the PR number first (the same
lookup that stamps the receipt), so omitting the flag is not a bypass; only
a PR with no dispatch_id in the register skips the check, loudly.

The escape hatch is its own flag, ``--override-contract-invalid``, separate
from ``--override-reason``: accepting a contract_invalid deliverable anyway
is a distinct judgment call from overriding a flaky CI run or an unrun
review gate. It is resolved AFTER the check: on a chain that is clean anyway
the flag is reported as unnecessary and nothing is stamped, so
``contract_invalid_override`` on a receipt always marks a real bypass. On a
refused chain a non-empty reason overrides visibly and is stamped onto the
``pr_merged`` receipt; an empty reason is refused (no silent bypass).

The hatch covers ONE refusal, the contract_invalid one (golf Bx, D4 /
OI-1666). The gate's other two refusals — an unreadable ledger and an empty
dispatch_id — are not judgments about the deliverable and stand regardless of
the flag; an unreadable ledger is repaired, not merged past. The door decides
on ``contract_invalid_ledger``'s machine-readable acceptance CODE, never on
the Dutch reason text.

Receipt written to t0_receipts.ndjson:
    event_type  : "pr_merged"
    pr_number   : <int>
    dispatch_id : <str, optional>
    conclusion  : "merged"
    merge_method: "squash" | "merge" | "rebase"
    pr_title    : <from gh api>
    branch      : <from gh api>
    merge_result: <dict — the last look of that preflight (ADR-109): run_id, head_sha,
                                 base_sha, result_tree, mode, state; absent when it did not look.
                                 After a pass also landed, parent, tree, blocker, test_command_changed>
    preflight_gates: <list of 11 dicts, one less for ``merge_result`` and for ``test_stability`` when off; see
                                 "Preflight ledger" below>
    pr_size     : <dict — ADR-088, on both receipts and on the pr_size record:
                                 verdict, lines, limit, limit_kind,
                                 security_paths_hit (first three), mode, source,
                                 reason, waived, detail, errors, and the grant
                                 judged under (grant_point_id, grant_ceiling,
                                 grant_quote, grant_by, grant_at; empty without
                                 one); verdict not_evaluated when never run>
    main_admission: <dict — the ``main`` preflight's admission (ADR-073): the
                                 ``main_window.Admission`` record plus ``overridden``
                                 and ``override_reason``; ``{"mode": "off", ...}``
                                 when no VNX_MAIN_UNVERIFIED_MAX is set>
    door_check  : <dict — ADR-061 contract (c), see "Door preflight" below>
    review_seats: <dict — the seat rule the merge was judged under (OI-2058,
                                 R5b; since R3b rule
                                 ``first_seat_or_every_seat_by_risk``, and since
                                 track tweede-stoel-op-signaal PR 4 the rule the
                                 key ``VNX_REVIEW_SEAT_RULE`` named, with that raw
                                 value in ``rule_value`` when the key was set):
                                 rule, pr_id, head_sha, the stack, the
                                 required seats and their source, the risk
                                 class with its reason and source, who
                                 filled which seat; under the signal rule also
                                 the signals that fired and every UNKNOWN input
                                 field; ``seats`` empty with ``verdict``
                                 ``overridden`` or ``not_evaluated`` when the
                                 review gate did not judge. Always written,
                                 so track closure tells a merge under the
                                 seat rule from one before it>
    contract_invalid_override: <dict, optional — {"flag", "reason"}, only
                                 present when --override-contract-invalid
                                 was used to bypass a contract_invalid latest
                                 receipt>

Preflight ledger (Golf Bx, D3 / OI-1665): the preflights above each
printed a verdict to the terminal and none of them reached the ledger, so
"which gate approved this merge" survived only as long as the pane did, and a
REFUSED merge left no record at all — the ``return EXIT_ERROR`` branches
in ``main()`` wrote nothing. Both branches now carry the same field,
``preflight_gates``: one record per gate in ``PREFLIGHT_ORDER``, each
``{"gate", "verdict", "message", "head_sha", "overridden",
"override_unnecessary", "override_not_applicable", "reason_code", "mode"}``.

``reason_code`` is the machine-readable cause the gate decided on, next to the
Dutch ``message`` (golf Bx, D4 / OI-1666). D3 landed this ledger an hour before
D4 landed those codes and the two never met: the door decided on a code and
recorded only prose, so telling three distinguishable refusals apart afterwards
was back to matching Dutch text — the exact failure class D4 removed inside the
door, reintroduced in the record it writes. Today the contract_invalid
preflight publishes a code vocabulary
(``contract_invalid_ledger.ACCEPTANCE_CODES`` plus ``REASON_CODE_GATE_SKIPPED``
for its own skip) and the branch-protection preflight three codes of its own
(``REASON_PROTECTION_*``, OI-1849); the other three carry ``""``, and the key is
written on every record either way. ``mode`` is the branch-protection
preflight's strictness for the project (``enforce``, ``warn`` or ``off``) and
``""`` on the rest.

The door SHORT-CIRCUITS on the first NO-GO (each preflight returns
EXIT_ERROR on its own, before the next one runs) and that stays exactly as
it was — it is the fail-closed property golf A and B built. So a refusal can
never carry all eleven real verdicts: the gates after the deciding one never ran.
They are recorded as ``verdict: "not_evaluated"`` naming the gate that
stopped the door, which is the point of the field — without it a gate that
never ran is simply absent from the record, and absence reads as silent
approval.

Refusal receipt written to t0_receipts.ndjson (a refused merge):
    event_type  : "pr_merge_refused"
    status      : "blocked"
    pr_number   : <int>
    dispatch_id : <str, optional — --dispatch-id, else resolved from the PR>
    conclusion  : "refused"
    refused_by  : <str — the gate whose NO-GO stopped the merge>
    head_sha    : <str — the head the gates judged, "" when unresolvable>
    preflight_gates, merge_result: <as above>
    main_admission: <dict, as above — ``{"verdict": "not_evaluated"}`` when a gate
                                 before the ``main`` preflight refused>
    door_check  : <dict, as above — not_evaluated when a gate before the door refused>

Its own event_type, NOT a ``pr_merged`` carrying ``conclusion: "refused"``:
every merged-PR reader in the tree filters on the literal string
``pr_merged`` and none of them reads ``conclusion`` (track_reconciler.py:320,
build_t0_state.py:999, pr_queue_state.py:128,
traceability_audit.py:610, digest/collectors/progress.py:63), so reusing the
event type would make every one of them count a refused merge as a merge.
``--dry-run`` writes no refusal receipt: that flag is documented as "no
merge, no write", and a governance record is a write.

Register event written to dispatch_register.ndjson:
    event       : "pr_merged"
    pr_number   : <int>
    dispatch_id : <str, optional>
    terminal    : "T0"

Branch-protection preflight (Golf B, B1): a fourth fail-closed gate after
contract_invalid. Live branch protection on main must match the project's
``branch_protection.yaml`` as committed on main, and this PR's own copy of that
YAML must not weaken main's (see ``_run_branch_protection_gate`` and
``scripts/lib/forge_protection_drift.py`` for the full four-step check). The
only override is ``--allow-weaken "<reason>"``, which accepts ONLY a weakening
the PR's own YAML edit introduces relative to main. Under ``enforce`` a drift
between live state and main's own declared YAML has no override at all (run
``apply_branch_protection.py`` first).

Target repo (OI-1849): the door merges into the PROJECT it is run for, not the
repo it is installed from. ``VNX_PROJECT_ROOT`` if set, else the git toplevel of
the cwd (``vnx_paths``, see ``scripts/lib/merge_target.py``) decides which repo
the CI run, the ADR numbers, the branch protection and the ``gh pr merge`` itself
go to, and ``doelrepo: owner/name`` is the first line of the output. The door's
own integrity is proven against the fabric (main for a checkout, the release tag
for an install), never against the target.

Strictness per project (OI-1849): ``enforcement: enforce | warn | off`` in the
project's ``.vnx/branch_protection.yaml`` (or ``scripts/forge/branch_protection.yaml``)
sets what the branch-protection preflight does. ``enforce`` is the default of a
file that does not say and blocks on drift. ``warn`` reports drift, in the output
and in the preflight record, and merges; a live state it cannot read for any
other reason than "Branch not protected" still refuses. ``off`` checks neither
drift nor weakening, and the record says so. A project with no such file at all
is treated as ``warn``, loudly. The CI gate is not softened by any of it.
``ci_workflow: "<name>"`` in the same file names the workflow the CI gate looks
for. Because the gate asks main's value of every later PR, a PR that changes,
adds or removes ``ci_workflow`` needs ``--allow-weaken "<reason>"`` under every
mode, ``off`` included, and also when main has no file yet: onboarding a project
is free, but the onboarding PR that names the workflow states why (operator
decision 2026-09-25).

Door preflight (deur D4, ADR-061): the seventh and last gate. When main's
``branch_protection.yaml`` lists ``vnx-gate/door`` in ``checks[]`` (the read the
branch-protection preflight already made), the door publishes that check on the
exact head through ``forge_gate_publisher`` from GO-evidence of the six gates
before it, reads it back and binds ``permit_id`` to its own run. A merge that does
not happen, an unknown outcome and an exception before a confirmed merge revoke it
(PATCH to ``failure``); a revocation that does not land is a blocker open item and
a non-zero exit. ``door_check`` on both receipts records it (contract (c)).

BILLING SAFETY: No Anthropic SDK. No direct API calls.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote

log = logging.getLogger(__name__)

SCRIPT_DIR = Path(__file__).resolve().parent
LIB_DIR = SCRIPT_DIR / "lib"
sys.path.insert(0, str(LIB_DIR))
sys.path.insert(0, str(SCRIPT_DIR))

#: The root of the RUNNING door: a fabric checkout, or an install
#: (``~/.vnx-system/versions/<v>``). Distinct from the merge target, which is the
#: project whose PR is being merged (OI-1849, see ``merge_target``). What proves
#: the door itself unedited (``_door_blob_hash_gate``) is judged here; what the
#: door judges the merge on is judged in ``_target_root()``.
ENGINE_ROOT = SCRIPT_DIR.parent

from vnx_paths import ensure_env, project_id_from_state_dir
from main_window import active_store, read_admission_config, read_window, admit as admit_main
from gate_identity import merge_identity
from governance_receipts import emit_governance_receipt, utc_now_iso
import forge_gate_publisher
import optional_features
from forge_gate_publisher import CONCLUSION_FAILURE, DOOR_CHECK_NAME, REVOKE_FAILED, REVOKED, ForgeCheckRunError
from merge_preflight_ci_check import check_ci_run_for_head, _resolve_override_reason
from merge_preflight_adr_check import check_adr_numbers_for_pr
from merge_preflight_merge_result import Unread, check_merge_result, read_landed, read_own_test, read_mode as read_merge_result_mode
from merge_preflight_stability import STABILITY_MODE, check_stability
from review_vendor import dispatch_spec_paths
from contract_invalid_ledger import (
    CODE_CONTRACT_INVALID,
    evaluate_deliverable_acceptance,
)
from forge_protection_drift import (
    BranchNotProtectedError,
    ENFORCEMENT_ENFORCE,
    ENFORCEMENT_OFF,
    ENFORCEMENT_WARN,
    MISSING_FILE_ENFORCEMENT,
    PROTECTION_YAML_SEARCH_PATHS,
    ProtectionConfigError,
    YamlFetchResult,
    ci_workflow_change,
    compare as compare_protection_state,
    fetch_ci_workflow_from_main,
    fetch_live_protection,
    fetch_project_yaml_from_ref,
    fetch_yaml_from_ref,
    is_weakening as protection_is_weakening,
    parse_protection_config,
    to_normalized_dict as protection_to_normalized_dict,
)
from merge_target import (
    MergeTarget,
    MergeTargetError,
    door_reference,
    read_install_version,
    resolve_merge_target,
)

EXIT_OK = 0
EXIT_ERROR = 1

# Matches internal PR labels: pure numeric (PR-42) and alphanumeric (PR-HYG-1, PR-TMUX-3, PR-ROUTE-1).
_PR_LABEL_RE = re.compile(r"\bPR-([A-Z0-9]+(?:-[A-Z0-9]+)*)\b", re.IGNORECASE)

# OI-1518: AppendResult.status values that count as a BINDING receipt landed.
# A grep of `AppendResult(` across the whole tree yields exactly two producers
# (lib/append_receipt_internals/idempotency.py: "appended" + "duplicate";
# lib/report_to_receipt_converter.py: "duplicate"). No third value exists, so
# this is an allowlist, not a blocklist: any other value is refused. The
# "unknown" default (a missing `append_status` key) is NOT a third value — it
# means "this code could not read the outcome", which is its own third branch:
# neither success nor a known fault, so it fails safe. Two failure shapes land
# here together: _emit_receipt raising, and _emit_receipt returning a status
# that is not recognized. Both must make the CLI exit non-zero.
_RECEIPT_OK_STATUSES = frozenset({"appended", "duplicate"})

#: The eleven preflights, in the exact order ``main()`` runs them. This order is
#: what makes a refusal record readable: the door short-circuits on the first
#: NO-GO, so everything at a later position never ran. ``door`` is last (deur D4,
#: ADR-061 §3): its permit is evidenced by the six before it and lies closest to
#: the merge.
PREFLIGHT_ORDER: tuple[str, ...] = (
    "ci",
    "pr_size",
    "review",
    "merge_result",
    "test_stability",
    "adr",
    "contract_invalid",
    "branch_protection",
    "main",
    "morning_pause",
    "door",
)
DOOR_GATE = "door"
MAIN_GATE = "main"
PAUSE_GATE = "morning_pause"
MERGE_RESULT_GATE = "merge_result"  # ADR-109: in mode off it has no record, also not ``not_evaluated``
STABILITY_GATE = "test_stability"  # ADR-129: the same in mode off
SWITCHED_GATES = (MERGE_RESULT_GATE, STABILITY_GATE)
#: ADR-088: after ``ci`` and before ``review``, so an oversized PR costs no review round.
PR_SIZE_GATE = "pr_size"
PR_SIZE_FIELDS = ("lines", "limit", "limit_kind", "security_paths_hit", "mode", "source")

#: ``main_admission`` on both receipts (ADR-073): what the ``main`` preflight read, or that it never ran.
MAIN_ADMISSION_NOT_EVALUATED: Dict[str, Any] = {"verdict": "not_evaluated"}
MAIN_ADMISSION_OFF: Dict[str, Any] = {
    "mode": "off", "verdict": "GO", "reason": "niet geconfigureerd", "max_unverified": None,
}

#: ``door_check`` on ``pr_merged`` and ``pr_merge_refused`` (ADR-061 contract (c)).
DOOR_CHECK_SCHEMA = 1
DOOR_STATE_PERMITTED, DOOR_STATE_NOT_REQUIRED, DOOR_STATE_NOT_EVALUATED = "permitted", "not_required", "not_evaluated"
REVOKE_NOT_NEEDED, REVOKE_SKIPPED_DRY_RUN = "not_needed", "skipped_dry_run"
MERGE_MERGED, MERGE_NOT_MERGED, MERGE_UNKNOWN = "merged", "not_merged", "unknown"

#: Third verdict value beside "GO" and "NO-GO" on a preflight record: this gate
#: never got a turn because an earlier one refused. It is written EXPLICITLY
#: rather than left out, because a gate that is simply missing from the record
#: is indistinguishable from one that approved (OI-1665).
VERDICT_NOT_EVALUATED = "not_evaluated"

#: The ``not_evaluated`` message for a merge whose CALLER never ran the door's
#: preflights at all (``merge_pr`` invoked directly, not via ``main()``). The
#: same principle one level up: a ``pr_merged`` receipt that simply OMITS
#: ``preflight_gates`` is indistinguishable from the ~23k receipts written
#: before the field existed, so the first reader has to fail open on both. The
#: key is therefore always written, and this message is what separates "no gate
#: ran, ever" from the short-circuit padding a refusal produces.
GATES_NOT_RUN_MESSAGE = "niet uitgevoerd: deze aanroep draaide de preflights van de deur niet"

#: ``reason_code`` for the contract_invalid preflight's own skip: no dispatch_id
#: was given and none could be derived from the PR, so the ledger was never
#: read and no acceptance code exists.
#:
#: Deliberately a DOOR literal and deliberately NOT a member of
#: ``contract_invalid_ledger.ACCEPTANCE_CODES``: that set is the closed
#: vocabulary of judgments the ledger produced, and a reader validating a code
#: against it must not be handed a value the ledger never returned. What it may
#: not be is the empty string — that is what a gate with no code vocabulary at
#: all carries, and reusing it here would make "this gate published no code"
#: and "this gate skipped without reading anything" the same record.
REASON_CODE_GATE_SKIPPED = "gate_skipped_no_dispatch_id"


def _preflight_record(name: str, gate: Dict[str, Any], head_sha: str = "") -> Dict[str, Any]:
    """One preflight's outcome, in the shape the ledger stores it.

    Read straight off the gate result the door already holds — no gate is ever
    re-run to fill this in (see ``TestShortCircuitUnchanged``). ``head_sha`` is
    the commit that gate judged; it is the same head for all of them (established
    once by ``_run_ci_gate``) and is carried per record so a single record is
    self-contained evidence rather than a pointer to a sibling field.

    ``reason_code`` is the machine-readable cause the gate DECIDED on (golf Bx,
    D4 / OI-1666). Without it this record held the verdict and the Dutch
    message and nothing else, so establishing afterwards WHICH refusal fired —
    a real contract_invalid, an unreadable ledger, an empty dispatch_id — meant
    matching that prose. Deciding on prose is the failure class D4 removed
    inside the door; a record that keeps only the prose puts it back one level
    up, where the reader is a digest or a human weeks later. The door and its
    record now name the same fact the same way.

    The two override fields travel for the same reason. ``overridden`` alone
    covers only one of the three things that can happen to an override flag:
    it was applied, it was passed but does not cover this refusal
    (``override_not_applicable``), or it was passed while the chain was clean
    and nothing needed bypassing (``override_unnecessary``). An operator who
    TRIED to override and was held is an audit fact of its own, and with only
    the first field that attempt and "no flag was passed at all" produce an
    identical record.

    ``mode`` (OI-1849) is the strictness the gate ran under: ``enforce``,
    ``warn`` or ``off``. Only the branch-protection preflight has one, because
    it is the only gate a project can soften (``enforcement`` in its
    ``branch_protection.yaml``); every other record carries ``""``. Without it a
    GO from a gate that was switched off reads exactly like a GO from one that
    checked and found nothing.

    Every key is written on every record, including for the gates that
    publish no code or no mode at all: they decide on their own logic and their
    record carries ``reason_code: ""``. That is the same rule ``VERDICT_NOT_EVALUATED``
    exists for: a key that is present on some records and absent on others
    forces its first reader to guess, and the natural repair for the resulting
    KeyError is a permissive default.
    """
    return {
        "gate": name,
        "verdict": str(gate.get("verdict") or "unknown"),
        "message": str(gate.get("message") or ""),
        "head_sha": head_sha or "",
        "overridden": bool(gate.get("overridden")),
        "override_unnecessary": bool(gate.get("override_unnecessary")),
        "override_not_applicable": bool(gate.get("override_not_applicable")),
        "reason_code": str(gate.get("reason_code") or ""),
        "mode": str(gate.get("mode") or ""),
        "pr_size": _pr_size_block(gate.get("pr_size")) if name == PR_SIZE_GATE else None,
        **{key: gate[key] for key in ("status", "optional_features", "waived_guarantees") if key in gate},
        **{key: gate[key] for key in ("evidence", "mode_note", "override_reason") if name in SWITCHED_GATES and key in gate},
    }


def _pr_size_block(block: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """``pr_size`` on its preflight record and on both receipts: every field always, empty when never measured."""
    empty: Dict[str, Any] = {"verdict": VERDICT_NOT_EVALUATED, "lines": None, "limit": None, "limit_kind": "",
                             "security_paths_hit": [], "mode": "", "source": "", "reason": "", "waived": "",
                             "detail": "", "errors": [], "grant_point_id": "", "grant_ceiling": None,
                             "grant_quote": "", "grant_by": "", "grant_at": ""}
    return dict(empty, **(block or {}))


def _pr_size_receipt_field(preflight_gates: Optional[list[Dict[str, Any]]]) -> Dict[str, Any]:
    """The ``pr_size`` block of the ``pr_size`` preflight record, for the receipt; ``not_evaluated`` when absent."""
    record = next((g for g in preflight_gates or [] if g.get("gate") == PR_SIZE_GATE), None)
    return _pr_size_block((record or {}).get("pr_size"))


def _preflight_ledger(
    evaluated: list[Dict[str, Any]],
    *,
    refused_by: str = "",
    unevaluated_message: str = "",
) -> list[Dict[str, Any]]:
    """The preflights in ``PREFLIGHT_ORDER``: those that ran, plus those
    that never got a turn marked ``not_evaluated``.

    ``refused_by`` names the gate whose NO-GO stopped the door; it goes into
    the message of every unevaluated record so a reader never has to
    reconstruct WHY a gate has no verdict. On the merge branch all of them have
    run and this pads nothing.

    ``unevaluated_message`` overrides that text for a caller whose gates did
    not run for a different reason than a short-circuit — see
    ``GATES_NOT_RUN_MESSAGE``. Both shapes use the same ``not_evaluated``
    verdict, so the message is what tells the two apart.

    A gate that did not run judged no commit, so its ``head_sha`` is empty —
    deliberately not the PR head, which would suggest it looked at it. Its
    ``reason_code`` is empty for the same reason: a gate that never ran reached
    no cause. The padding is built from ``_preflight_record`` itself rather than
    from a second literal, so the two shapes cannot drift apart — when D4's
    ``reason_code`` landed on the one and not the other, a reader met the key on
    three of the records and a KeyError on the rest.
    """
    default_message = (
        f"niet uitgevoerd: de deur stopte op de {refused_by}-preflight"
        if refused_by
        else "niet uitgevoerd"
    )
    by_name = {record["gate"]: record for record in evaluated}
    ledger: list[Dict[str, Any]] = []
    for name in PREFLIGHT_ORDER:
        record = by_name.get(name)
        if name in SWITCHED_GATES and (record is None or record["verdict"] == VERDICT_NOT_EVALUATED):
            ledger.extend([dict(record, message=unevaluated_message or default_message)] if record else [])
            continue
        if record is not None:
            ledger.append(record)
            continue
        ledger.append(_preflight_record(name, {
            "verdict": VERDICT_NOT_EVALUATED,
            "message": unevaluated_message or default_message,
        }))
    return ledger


def _extract_pr_id(subject: str) -> Optional[str]:
    """Extract internal PR-N/PR-LABEL from commit subject or PR title.

    Returns the first match as an uppercase string, e.g. "PR-HYG-1" or "PR-42".
    Returns None if no internal PR label is found.
    """
    m = _PR_LABEL_RE.search(subject)
    if m:
        return f"PR-{m.group(1).upper()}"
    return None


def _lookup_dispatch_id_by_pr_number(pr_number: int) -> str:
    """Look up dispatch_id in dispatch_register by pr_number. Best-effort, returns '' on miss."""
    try:
        from dispatch_register import read_events
        events = read_events()
        for ev in reversed(events):
            if ev.get("pr_number") == pr_number and ev.get("dispatch_id"):
                return str(ev["dispatch_id"])
    except Exception as e:
        log.warning("dispatch lookup failed: %s", e)
    return ""


#: The project the running merge goes into (OI-1849). Set by ``main()`` for the
#: length of one merge and reset after it. Ambient rather than threaded through
#: every helper because the helpers are the ones the suite (and the rest of the
#: door) already calls with fixed signatures; what matters is that there is ONE
#: value, decided once, and that ``_gh`` and every gate read it from here.
_ACTIVE_TARGET: Optional[MergeTarget] = None

#: The ``branch_protection.yaml`` reads of the running merge, by ``(root, ref)``.
#: Same lifetime as ``_ACTIVE_TARGET``: the door preflight reuses the
#: branch-protection preflight's read of main instead of fetching it again
#: (ADR-061 §4). ``None`` outside a run: nothing is kept between merges.
_PROTECTION_READS: Optional[Dict[Tuple[str, str], Tuple[str, YamlFetchResult]]] = None


def _target_root() -> Path:
    """Where every git/gh call that judges or performs this merge runs.

    The active target's project root during ``main()``. Outside it (a gate
    called on its own) the running door's own root: the pre-OI-1849 behavior,
    which for a fabric checkout is also the right answer.
    """
    return _ACTIVE_TARGET.project_root if _ACTIVE_TARGET is not None else ENGINE_ROOT


def _target_label() -> str:
    """``owner/name`` of the active target, for messages; its root outside ``main()``."""
    return _ACTIVE_TARGET.repo if _ACTIVE_TARGET is not None else str(ENGINE_ROOT)


def _gh(
    args: list[str], *, check: bool = False, timeout: int = 30, cwd: Optional[Path] = None,
) -> subprocess.CompletedProcess[str]:
    """Run a gh command and return the CompletedProcess.

    Runs in the merge target's project root unless ``cwd`` says otherwise, so
    ``gh pr view``/``gh pr merge`` and the ``{owner}/{repo}`` placeholder of
    every ``gh api`` call resolve to the repo being merged into, not to
    whatever directory the caller happened to be standing in (OI-1849). The
    one caller that passes ``cwd`` is the door-integrity check, which talks
    about the fabric's repo.
    """
    return subprocess.run(
        ["gh"] + args,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=check,
        cwd=str(cwd if cwd is not None else _target_root()),
    )


def _query_pr(pr_number: int) -> Optional[Dict[str, Any]]:
    """Return PR metadata from GitHub, or None on failure."""
    result = _gh([
        "pr", "view", str(pr_number),
        "--json", "number,title,state,headRefName,baseRefName,headRefOid,mergedAt,mergeCommit",
    ])
    if result.returncode != 0:
        return None
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return None


def _fetch_protection_yaml(project_root: Path, ref: str) -> Tuple[str, YamlFetchResult]:
    """The project's ``branch_protection.yaml`` at ``ref``, walking the reading order.

    ``forge_protection_drift.fetch_project_yaml_from_ref`` does the walk, so the door,
    ``pre_merge_gate`` and the ``merge_preflight_ci_check`` CLI read the same paths in the
    same order. The read of each path goes through this module's ``fetch_yaml_from_ref``.
    Within one run each ``(root, ref)`` is read once (``_PROTECTION_READS``).
    """
    key = (str(project_root), ref)
    if _PROTECTION_READS is not None and key in _PROTECTION_READS:
        return _PROTECTION_READS[key]
    read = fetch_project_yaml_from_ref(project_root, ref, fetch=fetch_yaml_from_ref)
    if _PROTECTION_READS is not None:
        _PROTECTION_READS[key] = read
    return read


def _project_ci_workflow(override_reason: Optional[str]) -> Tuple[Optional[str], str]:
    """The CI workflow name the project declares on main, as ``(name, error)``.

    Read by ``forge_protection_drift.fetch_ci_workflow_from_main``, the one reader every
    gate that asks for the workflow shares: main's copy, never a local one (the checkout
    the door runs beside may be on any branch, including the PR's). ``(None, "")`` means
    "the project declares none", and the workflow name then falls to
    the fabric default. A file that exists but cannot be read
    or parsed is an error: guessing a workflow name would put the CI gate on a workflow the
    project never named.

    Not read at all when the gate is being overridden: the reason alone decides
    that gate then, and the workflow name is not consulted.
    """
    if _resolve_override_reason(override_reason) is not None:
        return None, ""
    return fetch_ci_workflow_from_main(_target_root(), fetch=_ci_protection_read)


def _ci_protection_read(root, ref, path):
    """Serve the shared read at its actual path; keep the canonical search order."""
    found, fetched = _fetch_protection_yaml(root, ref)
    return fetched if path == found or fetched.not_found else YamlFetchResult(None, True, None)


def _door_features():
    """One snapshot from pinned main, shared with all later protection readers (ADR-092)."""
    try:
        main = _gh(["api", "repos/{owner}/{repo}/commits/main", "--jq", ".sha"])
    except (OSError, subprocess.SubprocessError) as exc:
        raise optional_features.OptionalFeatureRefused("branch_protection_unreadable", str(exc)) from exc
    sha = main.stdout.strip()
    if main.returncode != 0 or re.fullmatch(r"[0-9a-fA-F]{40}", sha) is None:
        raise optional_features.OptionalFeatureRefused("branch_protection_unreadable", "main SHA unreadable")
    path, fetched = _fetch_protection_yaml(_target_root(), sha)
    if fetched.error or (not fetched.not_found and not isinstance(fetched.text, str)):
        raise optional_features.OptionalFeatureRefused("branch_protection_unreadable", fetched.error or "empty read")
    if _PROTECTION_READS is not None:
        _PROTECTION_READS[(str(_target_root()), "main")] = (path, fetched)
    return optional_features.snapshot(active_store()[1], protection_yaml=fetched.text,
                                      protection_source=f"{path}@{sha}")


def _run_optional_ci_gate(pr_number: int, *, override_reason=None):
    """CI may be waived only by the snapshot's ci_requirement result; unknown state refuses."""
    try:
        states = _door_features()
        if type(states["ci"].on) is not bool:
            raise optional_features.OptionalFeatureRefused("ci_requirement_unreadable", "CI requirement is not boolean")
        waived = optional_features.waived_guarantees(None, snapshot=states)
    except optional_features.OptionalFeatureRefused as exc:
        return dict(verdict="NO-GO", message=f"OptionalFeatureRefused: {exc}", reason_code=exc.code), None
    if states["ci"].on is True:
        gate, pr_data = _run_ci_gate(pr_number, override_reason=override_reason)
    else:
        pr_data = _query_pr(pr_number)
        head, branch = (pr_data or {}).get("headRefOid"), (pr_data or {}).get("headRefName")
        valid = isinstance(head, str) and re.fullmatch(r"[0-9a-fA-F]{40}", head) and isinstance(branch, str) and branch.strip()
        gate = dict(verdict="GO" if valid else "NO-GO", status="waived" if valid else "refused",
                    reason_code="ci_not_required" if valid else "pr_head_unreadable",
                    message="CI waived: ci_requirement=false; VNX_CI_GATE_REQUIRED=" + states["ci"].value
                    if valid else "PR-head (sha/branch) unreadable; CI waiver cannot waive identity")
    evidence = {name: dict(feature=s.feature, on=s.on, value=s.value, source=s.source,
                           server_verified=False if name == "branch_protection" else s.server_verified)
                for name, s in states.items()}
    return dict(gate, optional_features=evidence, waived_guarantees=waived), pr_data


def _optional_evidence(records):
    """Copy recorded evidence only: direct/backfill callers did not take a snapshot."""
    ci = next((record for record in records or [] if record["gate"] == "ci"), {})
    look = {r["gate"]: r["evidence"] for r in records or [] if r["gate"] == MERGE_RESULT_GATE and "evidence" in r}
    return {**{key: ci[key] for key in ("optional_features", "waived_guarantees") if key in ci}, **look}


def _protection_record(gate, head_sha, evaluated):
    evidence = _optional_evidence(evaluated)
    if "optional_features" in evidence:
        state = evidence["optional_features"]["branch_protection"]
        state["server_verified"] = state["value"] == ENFORCEMENT_ENFORCE and gate.get("server_verified") is True
        if state["value"] == ENFORCEMENT_WARN:
            state["drift_fields"] = gate.get("drift_fields", [])
    return _preflight_record("branch_protection", gate, head_sha)


def _run_ci_gate(
    pr_number: int,
    *,
    override_reason: Optional[str] = None,
) -> tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    """Fail-closed merge gate: the project's CI workflow must have conclusion=success
    for the PR head.

    Resolves the PR head (sha + branch) via ``gh pr view`` and delegates the
    workflow-conclusion check to
    ``merge_preflight_ci_check.check_ci_run_for_head``, run in the merge
    target's project root. The workflow it looks for is ``ci_workflow`` from the
    project's YAML on main, else ``VNX CI``.
    Returns ``(gate, pr_data)``; the caller merges only when
    ``gate["verdict"] == "GO"``.

    A failed/empty PR query (no head sha or branch) is a NO-GO — the GitHub API
    not answering is a refusal with a message, never a silent pass. So is a
    project YAML that names a workflow but cannot be read.
    """
    pr_data = _query_pr(pr_number)
    head_sha = (pr_data or {}).get("headRefOid") or ""
    branch = (pr_data or {}).get("headRefName") or ""
    if not head_sha or not branch:
        return {
            "verdict": "NO-GO",
            "message": (
                f"PR-head (sha/branch) kon niet worden bepaald voor #{pr_number}: "
                "deze merge is niet toetsbaar"
            ),
            "overridden": False,
            "override_reason": None,
        }, pr_data
    project_workflow, workflow_error = _project_ci_workflow(override_reason)
    if workflow_error:
        return {
            "verdict": "NO-GO",
            "message": f"CI-workflow van het project kon niet worden bepaald: {workflow_error}",
            "overridden": False,
            "override_reason": None,
        }, pr_data
    # Passed only when the project declares one, so a project that does not
    # sees exactly the call it always saw.
    workflow_kwargs = {"project_workflow": project_workflow} if project_workflow else {}
    gate = check_ci_run_for_head(
        _target_root(),
        branch=branch,
        head_sha=head_sha,
        override_reason=override_reason,
        **workflow_kwargs,
    )
    return gate, pr_data


def _plain_base_ref(value: Any) -> str:
    """Strip leading origin/ and refs/heads/ prefixes; reject missing or empty refs."""
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"invalid base ref {value!r}")
    branch = re.sub(r"^(?:origin/|refs/heads/)+", "", value)
    if not branch:
        raise ValueError(f"empty branch in base ref {value!r}")
    return branch


def _is_round_on_head(spec: Any, pr_number: int, pr_head: Any) -> bool:
    """A round of this PR on its own head branch; every identity it carries must name this PR, and one must."""
    from pr_enforcement import _normalize_work_ref
    if not isinstance(spec, dict) or type(spec.get("schema_version", 1)) is not int or spec.get("schema_version", 1) != 1:
        return False
    work_ref, pr_id = spec.get("work_ref"), spec.get("pr_id")
    named = [] if work_ref is None else [isinstance(work_ref, str) and _normalize_work_ref(work_ref) == pr_head]
    if isinstance(pr_id, str) and pr_id.strip().isdecimal():
        named.append(int(pr_id) == pr_number)
    return bool(named) and all(named) and "base_ref" in spec and _plain_base_ref(spec["base_ref"]) == pr_head


def _target_dispatch(dispatch_id: str, pr_number: int, pr_head: Any, data_dir: Path) -> Optional[str]:
    """The id whose specs name the target: *dispatch_id*, else its first parent that is no clean round (ten steps, no id twice), else None."""
    seen: List[str] = []
    while dispatch_id and dispatch_id not in seen and len(seen) <= 10:
        seen.append(dispatch_id)
        paths, _ = dispatch_spec_paths(dispatch_id, data_dir=data_dir.resolve())
        if not paths or any(path.resolve() != path for path in paths):
            return dispatch_id
        specs = [json.loads(path.read_text(encoding="utf-8")) for path in paths]
        if not all(_is_round_on_head(spec, pr_number, pr_head) for spec in specs):
            return dispatch_id
        parents = [spec.get("parent_dispatch") for spec in specs]
        if any(p != parents[0] or not (p is None or isinstance(p, str)) for p in parents):
            raise ValueError(f"unusable parent_dispatch in the specs of {dispatch_id}: {parents}")
        dispatch_id = parents[0]
    return None


def _check_dispatch_base_ref(
    pr_number: int, pr_base: Any, dispatch_id: str, *, data_dir: Path, pr_head: Any = None,
) -> Dict[str, Any]:
    """Compare PR baseRefName with every staged spec's base_ref for this dispatch.

    Both refs lose leading origin/ and refs/heads/ prefixes. Outcomes: GO on
    agreement; NO-GO base_ref_mismatch on disagreement (including conflicting
    specs); GO with one WARNING when no spec or a base_ref field is absent.
    Invalid/unreadable evidence is NO-GO base_ref_unverifiable, never a warning.
    """
    missing, bases = [], {}
    try:
        asked_id = _target_dispatch(dispatch_id, pr_number, pr_head, data_dir)
        if asked_id != dispatch_id and dispatch_id:
            _plain_base_ref(pr_base)  # an unreadable target stays refused, also when no parent answers
        paths, why = (dispatch_spec_paths(asked_id, data_dir=data_dir.resolve()) if asked_id else
                      ([], "no parent of this round names a target" if dispatch_id else "no dispatch id supplied"))
        if paths is None:
            raise ValueError(why)
        for path in paths:
            if path.resolve() != path:
                raise ValueError(f"symlinked dispatch spec refused: {path}")
            spec = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(spec, dict):
                raise ValueError(f"dispatch spec is not an object: {path}")
            if "schema_version" in spec and (type(spec["schema_version"]) is not int or spec["schema_version"] != 1):
                raise ValueError(f"unsupported dispatch schema_version {spec['schema_version']!r}: {path}")
            if "base_ref" not in spec:
                missing.append(str(path))
            else:
                bases[str(path)] = _plain_base_ref(spec["base_ref"])
        if bases:
            actual = _plain_base_ref(pr_base)
            expected = set(bases.values())
            if len(expected) > 1 or actual not in expected:
                asked = repr(next(iter(expected))) if len(expected) == 1 else str(bases)
                return dict(_door_gate("NO-GO", f"base_ref_mismatch: PR #{pr_number} targets {actual!r}, "
                                       f"dispatch {asked_id} asked for {asked}"), reason_code="base_ref_mismatch")
    except (OSError, UnicodeError, ValueError) as exc:
        return dict(_door_gate("NO-GO", f"base_ref_unverifiable: dispatch {dispatch_id}: {exc}"),
                    reason_code="base_ref_unverifiable")
    if not paths or missing:
        reason = why if not paths else f"base_ref absent in {', '.join(missing)}"
        return dict(_door_gate("GO", f"WARNING: dispatch {dispatch_id!r}: base check could not apply: {reason}"),
                    reason_code="base_ref_not_applied")
    return _door_gate("GO", f"dispatch {dispatch_id}: PR base agrees with {actual!r}")


def _apply_dispatch_base_ref(
    args: argparse.Namespace, gate: Dict[str, Any], pr_data: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """After CI GO, apply the dispatch base check and emit any non-application warning."""
    if gate["verdict"] == "GO":
        base_gate = _check_dispatch_base_ref(
            args.pr, (pr_data or {}).get("baseRefName"), args.dispatch_id,
            data_dir=Path(ensure_env()["VNX_DATA_DIR"]), pr_head=(pr_data or {}).get("headRefName"),
        )
        if base_gate["verdict"] != "GO":
            return dict(gate, **base_gate)
        if base_gate.get("reason_code") == "base_ref_not_applied":
            print(base_gate["message"], file=sys.stderr)
    return gate


def _apply_pinned_head(args: argparse.Namespace, gate: Dict[str, Any], head_sha: Any) -> Dict[str, Any]:
    """``--head``: a NO-GO unless the head this door judges is exactly the commit that was accepted."""
    asked = getattr(args, "head", None)
    moved = _door_gate("NO-GO", f"head_moved: the door judged {head_sha or 'no head'}, --head asked for {asked!r}")
    return gate if asked is None or (asked and asked == head_sha) else dict(moved, reason_code="head_moved")


def _norm_pr_id(pr_id: str) -> str:
    """Deprecated alias for ``gate_obligations.normalise_pr_id``.

    Kept as a name so existing imports and tests keep resolving; the logic
    lives in gate_obligations, which the readiness report reads from too.
    """
    from gate_obligations import normalise_pr_id

    return normalise_pr_id(pr_id)


def _resolve_declared_gate(pr_number: int, *, state_dir: Path) -> str:
    """Resolve a PR's declared review gate from its door obligation.

    Delegates the join to ``gate_obligations.declared_gates_for_pr`` and keeps
    this function's own contract unchanged: the LAST declared gate wins, and
    an unreadable obligation store degrades to "" (a refusal at the merge
    gate) rather than raising into the merge path.
    """
    try:
        from gate_obligations import declared_gates_for_pr

        matches = declared_gates_for_pr(state_dir, pr_number)
        if matches:
            return matches[-1]
    except (ValueError, OSError) as exc:
        log.warning("review-gate obligation lookup failed: %s", exc)
    return ""


def _unjudged_seats_record(
    pr_number: int, head_sha: str, verdict: str, reason: str = "", base_branch: Any = None,
) -> Dict[str, Any]:
    """The ``review_seats`` a merge record carries when the review gate did not judge the seats.

    ``verdict`` is ``overridden`` (``--override-reason``) or ``not_evaluated``
    (a caller of ``merge_pr`` that ran no preflight). ``seats`` stays empty:
    nobody established them, and track closure then resolves them the way the
    door does instead of reading this merge as one from before the seat rule.
    ``base_branch`` is the PR's ``baseRefName`` when the door read it: closure
    reads the class against it, and without it the class is high.
    """
    from review_seat_evaluation import RISK_SEAT_RULE

    record: Dict[str, Any] = {
        "rule": RISK_SEAT_RULE,
        "pr_id": str(pr_number),
        "head_sha": head_sha or "",
        "seats": [],
        "source": "",
        "verdict": verdict,
    }
    if reason:
        record["override_reason"] = reason
    if base_branch:
        record["base_branch"] = base_branch
    return record


def _b3_override_refusal(b3_override: Optional[str]) -> Optional[Dict[str, Any]]:
    """NO-GO for an ``--override-b3`` without a reason; ``None`` when there is none or it has one."""
    if b3_override is None or b3_override.strip():
        return None
    return {
        "verdict": "NO-GO",
        "message": (
            '--override-b3 zonder reden geweigerd: geef --reason "..." mee; de override komt met '
            "zijn reden in het merge-record (geen stille bypass van de B3-cap)"
        ),
        "overridden": False,
        "override_reason": None,
        "gate": None,
    }


B3_OVERRIDE_ENV = "VNX_OVERRIDE_B3"
B3_OVERRIDE_REASON_ENV = "VNX_OVERRIDE_B3_REASON"
B3_OVERRIDE_CARRIER_FLAG = "flag"
B3_OVERRIDE_CARRIER_ENV = "env"
#: The label the refreshed ``vnx-gate/review`` summary gives its evidence (RG-4 round 3,
#: OI-2506): an actual ``--override-b3`` says so, a standing ``mergen-met-OI`` verdict
#: names itself instead of borrowing the override's words.
B3_OVERRIDE_LABEL = "B3 override"
VERDICT_EVIDENCE_LABEL = "mergen-met-OI"


def _b3_override_env_on() -> bool:
    """True when ``VNX_OVERRIDE_B3=1`` asks for the override (RG-5); only the literal ``1`` turns it on."""
    return (os.environ.get(B3_OVERRIDE_ENV) or "").strip() == "1"


def _b3_override_arg(args: argparse.Namespace) -> Optional[str]:
    """The B3 override reason for the review gate, from either carrier.

    ``None`` without an override, ``""`` for one without a reason (refused
    downstream with the door's existing message). The flag wins when both
    carriers are given; next to ``--override-b3``, RG-5 accepts
    ``VNX_OVERRIDE_B3=1`` with ``VNX_OVERRIDE_B3_REASON="..."``.
    """
    if getattr(args, "override_b3", False):
        return args.reason or ""
    if _b3_override_env_on():
        return os.environ.get(B3_OVERRIDE_REASON_ENV) or ""
    return None


def _b3_override_carrier(args: argparse.Namespace) -> str:
    """What carried the override reason: ``flag``, ``env``, or ``""`` when there is none."""
    if getattr(args, "override_b3", False):
        return B3_OVERRIDE_CARRIER_FLAG
    if _b3_override_env_on():
        return B3_OVERRIDE_CARRIER_ENV
    return ""


def _b3_override_kwargs(args: argparse.Namespace) -> Dict[str, Any]:
    """The review gate's B3 override keyword arguments: empty when no carrier asked for one."""
    b3_override = _b3_override_arg(args)
    if b3_override is None:
        return {}
    return {"b3_override": b3_override, "b3_carrier": _b3_override_carrier(args)}


def _run_review_gate(
    pr_number: int,
    *,
    override_reason: Optional[str] = None,
    b3_override: Optional[str] = None, b3_carrier: str = "", dry_run: bool = False,
) -> tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    """Fail-closed review-gate check: every review seat of the project is filled
    on this PR head before merge (OI-2058, R5b).

    Resolves the PR branch via ``gh pr view``, requires the door's obligation
    record (joined on the GitHub PR number), then delegates the seat
    evaluation to ``closure_verifier.check_review_gate_for_merge`` — the SAME
    truth ``vnx-gate/review``, ``vnx pr-ready`` and track closure use. Which
    seats: the project's review stack as a request on this head recorded it,
    else resolved fresh; the obligation's declared gate decides no seat.
    Returns ``(gate, pr_data)``; the caller merges only when
    ``gate["verdict"] == "GO"``. ``gate["review_seats"]`` is the seat record
    the ``pr_merged`` receipt carries.

    The result key is the bare PR number string (``str(pr_number)``): the
    governed obligation runner records gate results under that key regardless
    of any PR-N label the spec declared. A failed PR query, a missing
    obligation, or a missing/contradictory result is a NO-GO — an unverifiable
    state is a refusal, never a silent pass. ``override_reason`` is the escape
    hatch with the same semantics as the CI gate: non-empty skips the check
    visibly, empty is refused.

    ``b3_override`` (R1) is the reason of ``--override-b3``: ``None`` when the
    flag was not given, and an empty reason is refused. It skips nothing: the
    seats are still judged and every PASS must still be in the round ledger; it
    only lets the codex seat of a PR at the B3 cap count, and the merge record
    carries it with its reason (``review_seats.round_ledger.override``).
    ``b3_carrier`` (``flag`` or ``env``, RG-5) says which carrier supplied it
    and lands in the same record. ``dry_run`` (RG-4 round 3) is the door's own
    ``--dry-run``: the required check is then only rehearsed, never published.
    """
    pr_data = _query_pr(pr_number)
    if pr_data is None:
        return {
            "verdict": "NO-GO",
            "message": (
                f"PR-data kon niet worden opgevraagd voor #{pr_number}: "
                "review-gate-check niet toetsbaar"
            ),
            "overridden": False,
            "override_reason": None,
            "gate": None,
        }, pr_data
    branch = pr_data.get("headRefName") or ""
    head_sha = pr_data.get("headRefOid") or ""
    if not head_sha or not branch:
        # OI-1318: the sibling CI gate refuses here and this one did not. It
        # carried on with empty strings into check_review_gate_for_merge, whose
        # matcher then read "" as "no constraint" and accepted any result for
        # the PR — so the one path that could not establish which commit it was
        # merging was also the path that stopped asking. Same refusal, same
        # words, as _run_ci_gate.
        return {
            "verdict": "NO-GO",
            "message": (
                f"PR-head (sha/branch) kon niet worden bepaald voor #{pr_number}: "
                "review-gate-check niet toetsbaar"
            ),
            "overridden": False,
            "override_reason": None,
            "gate": None,
        }, pr_data

    # ── Escape hatch (same resolution + semantics as the CI gate) ─────────
    reason = _resolve_override_reason(override_reason)
    if reason is not None:
        if not reason:
            return {
                "verdict": "NO-GO",
                "message": (
                    "override zonder reden geweigerd: een override vereist een "
                    "niet-lege reden (geen stille bypass)"
                ),
                "overridden": True,
                "override_reason": reason,
                "gate": None,
            }, pr_data
        return {
            "verdict": "GO",
            "message": f"OVERRIDE: review-gate-check overgeslagen voor merge ({reason})",
            "overridden": True,
            "override_reason": reason,
            "gate": None,
            "review_seats": _unjudged_seats_record(pr_number, head_sha, "overridden", reason, pr_data.get("baseRefName")),
        }, pr_data

    # ── Declared gate from the door's obligation ──────────────────────────
    paths = ensure_env()
    state_dir = Path(paths["VNX_STATE_DIR"])
    gate_name = _resolve_declared_gate(pr_number, state_dir=state_dir)
    if not gate_name:
        return {
            "verdict": "NO-GO",
            "message": (
                f"geen review-gate-verplichting gevonden voor PR #{pr_number}: "
                "weiger merge zonder gate-verdict"
            ),
            "overridden": False,
            "override_reason": None,
            "gate": None,
        }, pr_data

    # R3b: the risk class is read against the base the PR itself names, passed
    # as read: a missing or malformed base makes the class high, never main.
    return _review_seats_verdict(
        pr_number, gate_name, state_dir, branch=branch, head_sha=head_sha, b3_override=b3_override,
        b3_carrier=b3_carrier, base_branch=pr_data.get("baseRefName"), dry_run=dry_run,
    ), pr_data


def _review_seats_verdict(
    pr_number: int, gate_name: str, state_dir: Path, *, branch: str, head_sha: str, b3_override: Optional[str],
    b3_carrier: str = "", base_branch: Any = None, dry_run: bool = False,
) -> Dict[str, Any]:
    """The seat evaluation of the review gate, with the ``--override-b3`` reason when one was given (R1).

    An ``--override-b3`` without a reason is refused (:func:`_b3_override_refusal`).
    The reason is passed only when given: the evaluation reads the round ledger
    either way, and an evaluator that predates the override is called as before.
    ``base_branch`` is the PR's ``baseRefName``, the base the risk class is read
    against (R3b).
    """
    refusal = _b3_override_refusal(b3_override)
    if refusal is not None:
        return refusal
    from closure_verifier import check_review_gate_for_merge
    from review_seat_evaluation import RISK_SEAT_RULE, active_seat_rule

    override_b3 = (
        {"b3_override": b3_override.strip(), "b3_override_carrier": b3_carrier} if b3_override else {}
    )
    # R3b: the risk class is read in the checkout being merged into. Outside
    # main() no target is active and the evaluation reads the store's own checkout.
    checkout = {"checkout": _ACTIVE_TARGET.project_root} if _ACTIVE_TARGET is not None else {}
    # PR 4: the one key, read through the one helper. A key-off call passes no
    # keyword at all, so it is byte-for-byte the call on main.
    seat_rule = active_seat_rule()
    rule_kwargs = (
        {"rule": seat_rule.rule, "rule_value": seat_rule.value}
        if seat_rule.rule != RISK_SEAT_RULE or seat_rule.value else {}
    )
    gate = check_review_gate_for_merge(
        str(pr_number), gate_name, state_dir / "review_gates" / "results", branch=branch, head_sha=head_sha,
        base_branch=base_branch, **rule_kwargs, **override_b3, **checkout,
    )
    return _refreshed_review_gate(
        gate, pr_number, head_sha, b3_override=b3_override or "", branch=branch, base_branch=base_branch,
        results_dir=state_dir / "review_gates" / "results", dry_run=dry_run,
    )


def _merge_evidence_reason(gate: Dict[str, Any]) -> str:
    """The evidence a GO under a standing ``mergen-met-OI`` verdict gives the refreshed check; ``""`` without one."""
    standing = ((gate.get("review_seats") or {}).get("round_ledger") or {}).get("merge_with_oi") or {}
    verdict_id = str(standing.get("verdict_id") or "")
    if not verdict_id:
        return ""
    return (f"mergen-met-OI {verdict_id} op kop {str(standing.get('head_sha') or '')[:12]}, goedgekeurd door de "
            f"operator op verdict, PR en kop, met de nasleep als geboekte open items")


def _refreshed_review_gate(
    gate: Dict[str, Any], pr_number: int, head_sha: str, *, b3_override: str, branch: str, base_branch: Any,
    results_dir: Path, dry_run: bool = False,
) -> Dict[str, Any]:
    """``gate`` GO with ``vnx-gate/review`` republished for this head first; NO-GO when that did not go out (RG-4).

    A merge under ``--override-b3`` or under a standing ``mergen-met-OI``
    verdict writes no gate record, so the required check would stay red on a head
    the door just cleared and branch protection would block the merge. The door
    calls RG-2's ``refresh_review_summary`` with the override reason or the
    verdict as evidence and refuses, naming the check, when nothing went out or
    what went out is not green.

    The evidence says what it is: an actual ``--override-b3`` keeps the
    ``B3 override`` label, and a verdict-driven refresh is labelled with the
    verdict (RG-4 round 3, OI-2506). A ``dry_run`` rehearses the same refresh —
    the publisher is not called, so no check-run leaves the machine, and the
    gate keeps the verdict it already had.

    A publication that went out is not a pass (RG-4 round 2): the required check
    can be republished red (``conclusion`` ``failure``/``action_required`` — the
    publisher and this door read the same records by different rules, and only a
    green check lets the merge through branch protection). The conclusion the
    publisher wrote is read from the payload ``refresh_review_summary`` returns;
    anything that is not ``success`` — including a missing or malformed
    conclusion — keeps the door NO-GO.
    """
    if gate.get("verdict") != "GO":
        return gate
    override = (b3_override or "").strip()
    reason = override or _merge_evidence_reason(gate)
    if not reason:
        return gate
    label = B3_OVERRIDE_LABEL if override else VERDICT_EVIDENCE_LABEL
    from forge_gate_publisher import CONCLUSION_SUCCESS, REVIEW_SUMMARY_CHECK_NAME, refresh_review_summary

    why = "de publicatie ging niet uit"
    try:
        publication = refresh_review_summary(
            pr_number, head_sha, b3_override=reason, results_dir=results_dir, branch=branch,
            base_branch=base_branch, b3_override_label=label, dry_run=dry_run,
        )
    # vnx-silent-except: a forge failure mid-merge is a refusal that names the
    # check, never a traceback that leaves the door without a verdict.
    except Exception as exc:
        publication, why = None, f"{type(exc).__name__}: {exc}"
    conclusion = str(publication.get("conclusion") or "") if isinstance(publication, dict) else ""
    if conclusion == CONCLUSION_SUCCESS:
        return gate
    if isinstance(publication, dict):
        why = f"de gepubliceerde check kreeg conclusie {conclusion or 'onbekend'!r}, niet success"
    return {
        **gate,
        "verdict": "NO-GO",
        "message": (
            f"de review-seats gaven GO, maar het verversen van de verplichte check {REVIEW_SUMMARY_CHECK_NAME} "
            f"voor kop {head_sha[:12]} leverde geen groene check op ({why}): de merge gaat niet door zolang "
            f"die check niet groen voor deze kop staat"
        ),
    }


# ---------------------------------------------------------------------------
# Shadow seat rule (track tweede-stoel-op-signaal, PR 2)
# ---------------------------------------------------------------------------

#: A full git head sha: the sample is drawn from exactly 40 hex characters.
_SIGNAL_SHA_RE = re.compile(r"[0-9a-fA-F]{40}")


def _signal_sha(value: Any) -> str:
    """``value`` as a full head sha, or ``UNKNOWN`` when it is none."""
    from review_seat_evaluation import UNKNOWN

    text = str(value or "").strip()
    return text if _SIGNAL_SHA_RE.fullmatch(text) else UNKNOWN


def _record_stack(record: Any) -> Tuple[str, ...]:
    """The review stack a seat record names (``stack``, else ``seats``); ``()`` when it names none."""
    raw = (record.get("stack") or record.get("seats")) if isinstance(record, dict) else None
    names: List[str] = []
    for item in raw if isinstance(raw, (list, tuple)) else ():
        name = str(item or "").strip()
        if name and name not in names:
            names.append(name)
    return tuple(names)


def _signal_evaluation(
    pr_number: int, head_sha: str, *, branch: str, base_branch: Any, state_dir: Path,
    b3_override: str, b3_carrier: str,
) -> Any:
    """The seat evaluation the shadow reads, gathered the way the review gate gathers it."""
    from review_seat_evaluation import evaluate_review_seats

    checkout = {"checkout": _ACTIVE_TARGET.project_root} if _ACTIVE_TARGET is not None else {}
    return evaluate_review_seats(
        str(pr_number), Path(state_dir) / "review_gates" / "results",
        branch=branch or None, head_sha=head_sha or None,
        b3_override=b3_override, b3_override_carrier=b3_carrier,
        base_branch=base_branch, **checkout,
    )


def _signal_risk(risk: Any) -> Tuple[str, Tuple[Tuple[str, str], ...]]:
    """``(class, (path, category) pairs)`` from a recorded risk reading; ``UNKNOWN`` when it is unreadable.

    Kept as a name for the shadow gatherer's callers; the one copy of the
    reading is ``review_seat_evaluation.signal_risk``.
    """
    from review_seat_evaluation import signal_risk

    return signal_risk(risk)


def _seat_signal_input(
    pr_number: int, head_sha: str, *, branch: str = "", base_branch: Any = None,
    state_dir: Path, b3_override: str = "", b3_carrier: str = "",
    review_seats: Optional[Dict[str, Any]] = None,
) -> Any:
    """The typed input of ``seats_for_signals`` for this merge, read from the seat evaluation.

    Every field the store cannot answer stays ``UNKNOWN``; the door's own
    record names no stack when the review gate did not judge it, and then the
    outcome, reviewer, counts and risk are ``UNKNOWN`` too.
    """
    from review_seat_evaluation import SeatSignalInput, UNKNOWN

    head = _signal_sha(head_sha)
    if head == UNKNOWN:
        # No exact head, no bound outcome: the empty scope would match every
        # head, so the evaluation is not attempted at all.
        return SeatSignalInput(stack=_record_stack(review_seats), head_sha=UNKNOWN)
    if not isinstance(review_seats, dict) or not review_seats:
        return SeatSignalInput(head_sha=head)
    if review_seats.get("verdict") in ("overridden", "not_evaluated"):
        return SeatSignalInput(stack=_record_stack(review_seats), head_sha=head)
    evaluation = _signal_evaluation(
        pr_number, head, branch=branch, base_branch=base_branch, state_dir=state_dir,
        b3_override=b3_override, b3_carrier=b3_carrier,
    )
    return _signal_input_from_evaluation(evaluation, head)


def _signal_input_from_evaluation(evaluation: Any, head: str) -> Any:
    """The typed input, from the seat evaluation and its round ledger (one copy, in review_seat_evaluation)."""
    from review_seat_evaluation import signal_input_for

    return signal_input_for(evaluation.required, evaluation.fills, evaluation.rounds, head)


def _shadow_seat_rule(
    pr_number: int, head_sha: str, *, branch: str = "", base_branch: Any = None,
    state_dir: Path, b3_override: str = "", b3_carrier: str = "",
    review_seats: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """The shadow reading of ``seats_for_signals`` for this merge: recorded, never acted on.

    Returns the rule name, the seats it would require, the signals that fired,
    the ``UNKNOWN`` input fields by name and the head. A failure while
    gathering the input is recorded as UNKNOWN fields: this function never
    raises and never blocks the merge.
    """
    from review_seat_evaluation import seats_for_signals

    head = _signal_sha(head_sha)
    try:
        signal_input = _seat_signal_input(
            pr_number, head_sha, branch=branch, base_branch=base_branch, state_dir=state_dir,
            b3_override=b3_override, b3_carrier=b3_carrier, review_seats=review_seats,
        )
        decision = seats_for_signals(signal_input)
    except Exception as exc:  # vnx-silent-except: the shadow is recorded evidence, never a reason to block a merge
        log.warning("shadow seat rule: the signal input could not be gathered: %s", exc)
        return _unknown_shadow_record(review_seats, head)
    return {**decision.to_record(), "head_sha": signal_input.head_sha}


def _unknown_shadow_record(review_seats: Any, head: str) -> Dict[str, Any]:
    """The shadow record of a gathering that failed: every readable field ``UNKNOWN``, never a raise."""
    from review_seat_evaluation import SIGNAL_SEAT_RULE, SeatSignalInput, seats_for_signals

    signal_input = SeatSignalInput(stack=_record_stack(review_seats), head_sha=head)
    try:
        return {**seats_for_signals(signal_input).to_record(), "head_sha": signal_input.head_sha}
    except Exception as exc:  # vnx-silent-except: even the all-UNKNOWN reading may not fail a merge
        log.warning("shadow seat rule: the all-UNKNOWN reading failed too: %s", exc)
        return {
            "rule": SIGNAL_SEAT_RULE, "seats": [], "signals": [],
            "unknown": list(signal_input.unknown_fields()), "head_sha": head,
        }


def _door_shadow_seat_rule(
    args: argparse.Namespace,
    head_sha: str,
    pr_data: Optional[Dict[str, Any]],
    review_gate: Dict[str, Any],
) -> Dict[str, Any]:
    """The shadow seat rule of one door run: recorded, never acted on.

    When the key is on, the review gate already evaluated the seats under the
    signal rule: that one evaluation feeds both the decision and this record
    (PR 4 folds the duplicate seat evaluation PR 2 left). With the key off the
    record stays exactly as PR 2 made it — a second, shadow-only reading. A
    failure while gathering lands as ``UNKNOWN`` fields inside
    ``_shadow_seat_rule`` and never blocks the merge.
    """
    from review_seat_evaluation import SIGNAL_SEAT_RULE

    record = (review_gate or {}).get("review_seats")
    if (
        isinstance(record, dict)
        and record.get("rule") == SIGNAL_SEAT_RULE
        and isinstance(record.get("signals"), list)
        and isinstance(record.get("unknown"), list)
    ):
        return {
            "rule": record["rule"],
            "seats": list(record.get("seats") or []),
            "signals": list(record["signals"]),
            "unknown": list(record["unknown"]),
            "head_sha": record.get("head_sha") or head_sha,
        }
    return _shadow_seat_rule(
        args.pr, head_sha,
        branch=(pr_data or {}).get("headRefName") or "",
        base_branch=(pr_data or {}).get("baseRefName"),
        state_dir=Path(ensure_env()["VNX_STATE_DIR"]),
        b3_override=_b3_override_arg(args) or "", b3_carrier=_b3_override_carrier(args),
        review_seats=review_gate.get("review_seats"),
    )


def _run_adr_gate(pr_number: int, *, pr_data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Fail-closed merge gate (Golf B, B6): an ADR file added by this PR must
    not reuse a number already on the real base branch.

    Delegates to ``merge_preflight_adr_check.check_adr_numbers_for_pr``, which
    reads the PR's added files and the real base-branch tree via the GitHub
    API — never a local ``origin/main`` ref (see that module's docstring for
    why: the door never fetches, so a local ref is only as fresh as the last
    incidental fetch). No override: a colliding ADR number is always a
    refusal.

    OI-1518 recovery (leeszetel finding 2): ``pr_data`` — already resolved by
    ``_run_ci_gate`` — carries the PR's ``state``. When ``state == "MERGED"``,
    this call is the OI-1518 recovery route: an operator re-running
    ``pr_merge.py --pr N`` after a merge whose receipt did not land. The PR's
    own ADR file is by then already sitting on the base branch (the merge put
    it there), so the live check would refuse every such recovery run on an
    ADR PR by construction (#1790/#1792 measured NO-GO once merged). Skipped
    here, loudly, ONLY for an already-merged PR — never via an override flag,
    which would defeat "a colliding number is always a refusal" for a PR that
    is still open.

    Leeszetel finding 7: the base branch to check against is the PR's own
    ``baseRefName`` from ``pr_data``, not a hardcoded ``"main"`` — a PR
    targeting a non-main base is compared against its real base instead of
    silently assuming main.
    """
    if (pr_data or {}).get("state") == "MERGED":
        return {
            "verdict": "GO",
            "message": (
                f"ADR-preflight overgeslagen: PR #{pr_number} staat al op GitHub als "
                "MERGED (OI-1518-herstelroute: dit ADR-nummer staat door de merge zelf "
                "al op de basisbranch)"
            ),
            "colliding_number": None,
            "pr_file": None,
            "main_file": None,
        }
    base_ref = (pr_data or {}).get("baseRefName") or "main"
    return check_adr_numbers_for_pr(pr_number, project_root=_target_root(), base_ref=base_ref)


def _run_contract_invalid_gate(
    dispatch_id: str,
    *,
    pr_number: Optional[int] = None,
    override_reason: Optional[str] = None,
) -> Dict[str, Any]:
    """Fail-closed merge gate (Golf B, B7): the latest DELIVERABLE-OUTCOME
    receipt on record for ``dispatch_id`` must not be ``contract_invalid``
    (OI-1638 gevolg 3).

    DISPATCH_RULES.md §14 gevolg 3 names ``is_deliverable_acceptable`` as the
    gate a closer must call before treating a dispatch's deliverable as
    done, and originally pointed at ``verify_pr_closure()`` as the intended
    call site. That call site is wrong: the merge door is the one place that
    sees the real ``main`` at the moment of merge, while the closure
    verifier only reads afterwards and cannot stop a merge already in
    flight. This is the corrected call site (see that doc section, corrected
    alongside this dispatch).

    Reads from the SAME receipts file ``emit_governance_receipt`` resolves to
    when given no ``receipts_file`` (``ensure_env()``'s ``VNX_STATE_DIR`` /
    ``t0_receipts.ndjson``) — the check and the write it gates must see the
    same ledger.

    An empty ``dispatch_id`` no longer walks straight past the gate: the door
    resolves it from ``pr_number`` first, via the SAME
    ``_lookup_dispatch_id_by_pr_number`` that ``merge_pr`` already uses to
    stamp the ``pr_merged`` receipt. Omitting ``--dispatch-id`` therefore
    stops being an escape hatch that needs no reason — the merge still gets
    the receipt chain stamped on it either way, so the gate must judge that
    same chain. Only when the register has no dispatch_id for this PR does
    the check skip, LOUDLY (``pr_merge`` has never required ``--dispatch-id``
    — an unresolvable PR genuinely has no chain to check).

    ``override_reason`` (``--override-contract-invalid``) is a SEPARATE
    escape hatch from ``--override-reason`` (already wired to the CI and
    review gates): accepting a contract_invalid deliverable anyway is a
    distinct judgment call from overriding a flaky CI run or an unrun review
    gate, so it gets its own flag rather than silently piggy-backing on
    ``--override-reason``.

    Unlike the other gates' hatch, this one is resolved AFTER the ledger read,
    not before it. Checked before, the flag alone produced ``overridden:
    True`` on a chain that was clean anyway, and ``main()`` then stamped
    ``contract_invalid_override`` onto the ``pr_merged`` receipt — an audit
    field claiming a bypass that never happened, which reads in the trail as
    a governed failure someone waved through. So: run the check first, and
    only let the flag matter when the verdict without it would have been
    NO-GO. On a clean chain the flag is reported as unnecessary and nothing
    is stamped; on a dirty chain a non-empty reason overrides visibly and an
    empty one is refused (no silent bypass).

    And it only covers its OWN refusal (golf Bx, D4 / OI-1666). The gate
    refuses in three distinguishable cases — the real contract_invalid, an
    unreadable ledger, and an empty dispatch_id — and this branch used to set
    GO on all three, because ``is_deliverable_acceptable`` returned a bool
    plus Dutch prose and nothing that could be decided on. An operator who
    means "I know about that contract_invalid" was thereby silently also
    waving through "I cannot read the ledger", where the right move is to
    repair it. The decision is now on
    ``evaluate_deliverable_acceptance``'s ``code``: only
    ``CODE_CONTRACT_INVALID`` may be overridden, any other refusal stands
    with ``override_not_applicable: True`` and ``overridden: False`` (no
    bypass happened, so nothing may be stamped as one). Deliberately not a
    match on the message text — that prose is a message for a human and
    breaks on the first rewording, in the permissive direction.

    Applicability is judged BEFORE the reason's emptiness: a flag that does
    not cover this refusal is no override at all, so there is nothing to
    demand a reason for. Both orders refuse; this one names the real cause.

    ``overridden`` is True on exactly one branch: the one that returns GO
    because a real reason bypassed a real contract_invalid. Every other use of
    the flag — inapplicable, unnecessary, or refused for lacking a reason —
    leaves it False, because no bypass happened on any of them and the field is
    copied verbatim into the ``pr_merged``/``pr_merge_refused`` record.

    ``reason_code`` travels out of this function on every branch, so the record
    it lands in can name the cause the door decided on instead of only the
    Dutch message. Its values are ``contract_invalid_ledger.ACCEPTANCE_CODES``
    plus this module's ``REASON_CODE_GATE_SKIPPED`` for the skip above, which
    never reaches the ledger.
    """
    did = (dispatch_id or "").strip()
    resolved_from_pr = False
    if not did and pr_number is not None:
        did = _lookup_dispatch_id_by_pr_number(pr_number).strip()
        resolved_from_pr = bool(did)

    if not did:
        suffix = f" (en niet af te leiden uit PR #{pr_number})" if pr_number is not None else ""
        return {
            "verdict": "GO",
            "message": f"contract_invalid-check overgeslagen: geen dispatch-id{suffix}",
            "skipped": True,
            "overridden": False,
            "override_reason": None,
            "override_unnecessary": False,
            "override_not_applicable": False,
            "reason_code": REASON_CODE_GATE_SKIPPED,
            "resolved_from_pr": False,
        }

    paths = ensure_env()
    receipts_path = Path(paths["VNX_STATE_DIR"]) / "t0_receipts.ndjson"
    acceptance = evaluate_deliverable_acceptance(did, receipts_path)
    acceptable, reason = acceptance.acceptable, acceptance.reason

    origin = f" (dispatch-id afgeleid uit PR #{pr_number})" if resolved_from_pr else ""
    result: Dict[str, Any] = {
        "verdict": "GO" if acceptable else "NO-GO",
        "message": f"{reason}{origin}",
        "skipped": False,
        "overridden": False,
        "override_reason": None,
        "override_unnecessary": False,
        "override_not_applicable": False,
        "reason_code": acceptance.code,
        "resolved_from_pr": resolved_from_pr,
    }

    if override_reason is None:
        return result

    # ── Escape hatch, resolved against the verdict the check just produced ──
    if acceptable:
        result["message"] = (
            f"{result['message']} — --override-contract-invalid was niet nodig "
            f"(de keten is schoon); geen override op de receipt"
        )
        result["override_unnecessary"] = True
        return result

    # The refusal must be the one this flag is FOR. Judged on the acceptance
    # code, never on the message: those strings are Dutch prose for a human.
    if acceptance.code != CODE_CONTRACT_INVALID:
        result["message"] = (
            f"{result['message']} — --override-contract-invalid geldt alleen voor "
            f"een contract_invalid-uitkomst, niet voor '{acceptance.code}'; "
            f"deze weigering blijft staan"
        )
        result["override_not_applicable"] = True
        return result

    reason_text = override_reason.strip()
    if not reason_text:
        result["verdict"] = "NO-GO"
        result["message"] = (
            "override zonder reden geweigerd: --override-contract-invalid "
            "vereist een niet-lege reden (geen stille bypass)"
        )
        # NOT ``overridden: True``. The verdict stays NO-GO, so nothing was
        # bypassed — the same rule the branch two above already applies to an
        # inapplicable flag, and the same one this function's docstring states
        # for a clean chain. It is not a cosmetic field either: ``main`` builds
        # the ``contract_invalid_override`` audit stamp from it, and
        # ``_preflight_record`` copies it straight into the preflight ledger, so
        # a True here put "this merge door was overridden" into the very record
        # written to prove it refused.
        #
        # ``override_reason`` keeps the empty string rather than ``None``: the
        # flag WAS passed here, and the distinction from the branches that leave
        # it None is the only in-band trace of an attempt that carried no reason.
        result["overridden"] = False
        result["override_reason"] = reason_text
        return result

    result["verdict"] = "GO"
    result["message"] = (
        f"contract_invalid-check overgeslagen voor {did} ({reason_text}) — "
        f"zonder de vlag was dit NO-GO: {reason}"
    )
    result["overridden"] = True
    result["override_reason"] = reason_text
    return result


#: ``reason_code`` values the branch-protection preflight publishes (OI-1849), next
#: to its ``mode``. A clean run under ``enforce`` carries ``""``, like the other
#: gates that decide on their own logic. These three exist because a GO is no
#: longer one thing: it can mean "checked and clean", "not checked at all", or
#: "checked and merged past a finding", and a reader of the ledger must not have
#: to match Dutch prose to tell them apart.
REASON_PROTECTION_OFF = "enforcement_off"
REASON_PROTECTION_FILE_MISSING = "protection_file_missing"
REASON_PROTECTION_WARNED = "enforcement_warn_findings"


def _no_go_protection(message: str, mode: str = "") -> Dict[str, Any]:
    return {
        "verdict": "NO-GO", "message": message, "overridden": False, "override_reason": None,
        "mode": mode,
    }


#: Every file whose CONTENT decides what this door refuses. Hashing only the
#: entry point was not enough: the entry point delegates its actual judgment
#: to these libraries, so a one-line edit to ``is_weakening`` neutralizes the
#: branch-protection preflight while ``scripts/pr_merge.py`` stays
#: byte-identical to main and the integrity check reports GO (measured by the
#: B1 read-seat on 2026-09-07 — that exact mutation passed unseen while 14
#: tests went red on it). ``merge_target.py`` joined with OI-1849: it decides
#: which repo every other check is pointed at. ``vnx_paths.py`` resolves the
#: project root (and the state dir) that decision starts from, and
#: ``ci_contexts.py`` supplies the check identities (``ANY_APP_ID``,
#: ``RequiredCheck``) the drift comparison judges.
#: This tuple lists every file whose content decides what the door allows or
#: publishes; the two forge files (``forge_gate_publisher.py``,
#: ``forge_check_run.py``) decide whether a permit is published (OI-2667).
#: The ``pr_size`` preflight (ADR-088) trusts ``pr_size_policy.py`` for its verdict
#: and ``review_risk_class.py`` for the changed-line count it judges.
_DOOR_INTEGRITY_PATHS = (
    "scripts/pr_merge.py",
    "scripts/lib/forge_protection_drift.py",
    "scripts/lib/merge_preflight_adr_check.py",
    "scripts/lib/merge_preflight_ci_check.py",
    "scripts/lib/merge_preflight_merge_result.py",
    "scripts/lib/merge_preflight_stability.py",
    "scripts/lib/merge_result_gate.py",
    "scripts/lib/merge_result_store.py",
    "scripts/lib/contract_invalid_ledger.py",
    "scripts/lib/merge_target.py",
    "scripts/lib/vnx_paths.py",
    "scripts/lib/ci_contexts.py",
    "scripts/lib/forge_gate_publisher.py",
    "scripts/lib/forge_check_run.py",
    "scripts/lib/pr_size_policy.py",
    "scripts/lib/review_risk_class.py",
    "scripts/lib/optional_features.py",
    "scripts/lib/gate_profile.py",
)


def _door_blob_hash_gate(engine_root: Path) -> Dict[str, Any]:
    """Golf B, B1: the merge door only runs its preflight checks from a door that
    is byte-identical to the published one. A fix-forward pushed straight to a
    feature branch (bypassing review of the door's own code) must not be able to
    weaken what this door enforces just by running from a stale or edited local
    checkout. Compares the git blob hash of every file in
    ``_DOOR_INTEGRITY_PATHS`` (``git hash-object``, computed locally in
    ``engine_root``) against the sha GitHub reports for that same path in the
    fabric's repo (the contents API's ``sha`` field IS a git blob hash;
    measured equal on this repo's own ``scripts/pr_merge.py`` on 2026-09-07).
    Any mismatch refuses, naming the files that differ; an unreadable local or
    remote hash refuses too (fail-closed).

    ``engine_root`` is the root of the RUNNING door, and the remote read runs in
    it too, so it names the fabric's repo and never the merge target's (OI-1849).
    What it is compared to depends on what it is (``merge_target.door_reference``):
    a dev checkout to ``main``; a central install to the tag it says it is
    (``v<VERSION>``), because main moves on after a release is cut and a
    comparison to main would refuse every install that is not on the latest
    commit.
    """
    try:
        ref, label = door_reference(engine_root)
    except MergeTargetError as exc:
        return _no_go_protection(f"deur-integriteit niet toetsbaar: {exc}")
    encoded_ref = quote(ref, safe="")

    mismatched: list[str] = []
    for path in _DOOR_INTEGRITY_PATHS:
        local = subprocess.run(
            ["git", "hash-object", path],
            cwd=str(engine_root), capture_output=True, text=True, timeout=15,
        )
        if local.returncode != 0:
            return _no_go_protection(
                f"git hash-object op {path} faalde: deur-integriteit niet toetsbaar "
                f"({(local.stderr or '').strip()[:200]})"
            )
        local_hash = (local.stdout or "").strip()

        remote = _gh([
            "api", f"repos/{{owner}}/{{repo}}/contents/{path}?ref={encoded_ref}", "--jq", ".sha",
        ], cwd=engine_root)
        if remote.returncode != 0:
            return _no_go_protection(
                f"sha van {path} op {ref} kon niet worden opgevraagd: deur-integriteit "
                f"niet toetsbaar ({(remote.stderr or '').strip()[:200]})"
            )
        remote_hash = (remote.stdout or "").strip()
        if not remote_hash or local_hash != remote_hash:
            mismatched.append(path)

    if mismatched:
        if ref == "main":
            return _no_go_protection(
                "de draaiende deur wijkt af van de versie op main (" + ", ".join(mismatched)
                + "): de deur draait alleen uit de hoofd-checkout op main"
            )
        return _no_go_protection(
            f"de draaiende deur wijkt af van {label} (" + ", ".join(mismatched)
            + "): een installatie moet byte-identiek zijn aan zijn eigen release"
        )
    return {
        "verdict": "GO",
        "message": f"deur-integriteit: {len(_DOOR_INTEGRITY_PATHS)} deurbestanden identiek aan {label}",
        "overridden": False, "override_reason": None,
    }


def _run_branch_protection_gate(
    pr_number: int,
    *,
    pr_data: Optional[Dict[str, Any]] = None,
    allow_weaken_reason: Optional[str] = None,
) -> Dict[str, Any]:
    """Fail-closed merge gate (Golf B, B1): live branch protection on main
    must match the project's ``branch_protection.yaml`` as committed on
    main, and this PR's own copy of that YAML must not weaken main's.

    Everything the gate reads (the YAML at main, the YAML at the PR head, live
    protection) is read from the merge TARGET's repo (``_target_root()``), the
    same repo ``gh pr merge`` and the CI gate go to (OI-1849). The file is
    ``.vnx/branch_protection.yaml`` if the project has one, else
    ``scripts/forge/branch_protection.yaml`` (``PROTECTION_YAML_SEARCH_PATHS``).

    Four checks, in order, each a refusal on its own:

    (a) The RUNNING door must be byte-identical to its published copy
        (``_door_blob_hash_gate`` over ``_DOOR_INTEGRITY_PATHS``: main for a
        checkout, its own release tag for an install). The door only runs any
        of the checks below from an unedited door. FIRST, not last: every step
        after this one has a branch that returns early, and a check that proves
        the door is unedited is worthless when the edited door can route around
        it. The missing-file no-op in (b) did exactly that, as the bootstrap
        no-op before it.
    (b) Read main's YAML via the contents API (never a local ref — the door
        never fetches). A confirmed 404 on every candidate path, at a ref
        confirmed to exist, means the project has no such file: a loud ``warn``
        GO (nothing to check against, nothing blocked). Any other read/parse
        failure blocks, including a 404 whose ref cannot be confirmed, which is
        indistinguishable from an unknown ref or an unresolvable repo (see
        ``forge_protection_drift._confirm_ref_exists``). The file's
        ``enforcement`` (``enforce``, ``warn`` or ``off``; absent means
        ``enforce``) is the door's strictness for this project: ``off`` skips
        (c) and (d), GO, and the preflight record says the gate was off.
        Neither the missing-file GO nor ``off`` skips the CI floor: the PR
        head is read anyway, and a ``ci_workflow`` it changes, adds or removes
        needs ``--allow-weaken "<reason>"`` (``_judge_ci_workflow_floor``).
    (c) Live protection on main must match main's own declared YAML. Under
        ``enforce`` any drift blocks, with the differing fields named. No
        override: a drift here means ``apply_branch_protection.py`` must be run
        first, not that this merge should be waved through. Under ``warn`` the
        same drift (and "Branch not protected", which is what a repo without
        protection answers) is reported and the merge goes on. Any other
        failure to read live state (auth, network, rate limit) refuses under
        ``warn`` too: it says nothing about the repo.
    (d) This PR's own version of the YAML (read at the PR's head sha, same
        contents API) must not weaken main's version
        (``forge_protection_drift.is_weakening``, which includes lowering
        ``enforcement`` and changing, adding or removing ``ci_workflow``: the CI
        gate asks main's value of every later PR). Deleting the file counts as
        the ultimate weakening.
        Blocks without ``--allow-weaken "<reason>"`` (empty reason refused, no
        silent bypass) under ``enforce`` and ``warn`` alike: ``warn`` softens
        what the door does about DRIFT, never what it lets a PR do to the
        declaration.

        Reader-for-field contract: the parser used here (``parse_protection_config``)
        is the LOCAL checkout's code, which step (a) has just proven
        byte-identical to its published copy, never the PR's own copy. A PR that
        adds a new schema field to ``branch_protection.yaml`` AND teaches the
        reader that field in the same PR can therefore never pass this
        step: main's reader, the only one running, does not know the field
        yet. Extending the schema is always two PRs, reader first, field
        second. See docs/operations/FORGE_GATE.md § "Contract:
        branch_protection.yaml uitbreiden gaat in twee PR's (OI-1672)" for
        the measured cases and the exact refusal text.

    No override besides ``--allow-weaken``: a drift found in (c) under
    ``enforce`` or an unreadable/unparseable state anywhere else has no escape
    hatch.

    The result carries ``mode`` (``enforce``/``warn``/``off``, ``""`` when the
    gate never got as far as reading it) and, under ``warn``, the ``warnings``
    it merged past; both land in the preflight record.
    """
    target_root = _target_root()

    door_check = _door_blob_hash_gate(ENGINE_ROOT)
    if door_check["verdict"] != "GO":
        return door_check

    main_path, main_yaml = _fetch_protection_yaml(target_root, "main")
    if main_yaml.not_found:
        return _judge_project_without_protection_file(
            pr_number, target_root, pr_data=pr_data, allow_weaken_reason=allow_weaken_reason,
        )
    if main_yaml.error:
        return _no_go_protection(f"branch-protection-YAML op main niet leesbaar: {main_yaml.error}")
    try:
        main_config = parse_protection_config(main_yaml.text or "")
    except ProtectionConfigError as exc:
        return _no_go_protection(f"branch-protection-YAML op main ongeldig: {exc}")
    main_norm = protection_to_normalized_dict(main_config)
    mode = main_config.enforcement

    if mode == ENFORCEMENT_OFF:
        return _judge_enforcement_off(
            pr_number, target_root, main_path, main_config.ci_workflow,
            pr_data=pr_data, allow_weaken_reason=allow_weaken_reason,
        )
    warn_only = mode == ENFORCEMENT_WARN
    warnings: List[str] = []
    drift_fields: List[str] = []

    try:
        live_norm = fetch_live_protection(target_root, branch="main")
    except BranchNotProtectedError as exc:
        # The one live-read failure that is an answer about the repo: nothing on
        # main is protected. Blocks under enforce, is reported under warn.
        if not warn_only:
            return _no_go_protection(f"live branch-protection niet leesbaar: {exc}", mode)
        warnings.append(f"live branch-protection niet leesbaar, drift niet getoetst: {exc}")
        drift_fields = ["branch_protection"]
    except Exception as exc:
        # Broad by intent, and a refusal under every mode: auth, network, a
        # rate limit or an unparseable answer say nothing about the repo, so
        # warn cannot report it as "no protection" and merge on.
        return _no_go_protection(f"live branch-protection niet leesbaar: {exc}", mode)
    else:
        diffs = compare_protection_state(main_norm, live_norm)
        drift_fields = sorted({d["field"] for d in diffs})
        if diffs:
            fields = ", ".join(sorted({d["field"] for d in diffs}))
            drift = f"branch-protection wijkt af van {main_path} op main: {fields}"
            if not warn_only:
                return _no_go_protection(drift, mode)
            warnings.append(drift)

    pr_config, head_has_no_file, refusal = _fetch_head_protection(target_root, pr_number, pr_data, mode)
    if refusal is not None:
        return refusal
    if head_has_no_file:
        return _no_go_protection(
            f"deze PR verwijdert de branch-protection-YAML ({', '.join(PROTECTION_YAML_SEARCH_PATHS)}): "
            "branch-protection kan niet meer worden gehandhaafd "
            "(wil je de toetsing bewust uitzetten: enforcement: off, met --allow-weaken)",
            mode,
        )
    pr_norm = protection_to_normalized_dict(pr_config)

    weakening, weak_fields = protection_is_weakening(main_norm, pr_norm)
    reason = None
    if weakening:
        refusal = _refuse_unaccepted_weakening(weak_fields, allow_weaken_reason, mode)
        if refusal is not None:
            return refusal
        reason = (allow_weaken_reason or "").strip()

    return _protection_go(mode, weakening, weak_fields, reason, warnings, drift_fields)


def _protection_go(mode, weakening, weak_fields, reason, warnings, drift_fields):
    """The existing GO message plus the measurement of live server protection."""
    warn_only = mode == ENFORCEMENT_WARN
    result: Dict[str, Any] = {
        "verdict": "GO", "mode": mode, "overridden": False, "override_reason": None,
        "server_verified": mode == ENFORCEMENT_ENFORCE and not drift_fields, "drift_fields": drift_fields,
    }
    if weakening:
        message = (
            f"OVERRIDE: branch-protection-verzwakking geaccepteerd ({reason}): "
            + ", ".join(weak_fields)
        )
        result["overridden"] = True
        result["override_reason"] = reason
    elif warn_only:
        message = "branch-protection (enforcement: warn): geen drift, PR verzwakt niets"
    else:
        message = "branch-protection: geen drift, PR verzwakt niets"
    if warnings:
        message = f"{message}; WARN (enforcement: warn, merge gaat door): " + "; ".join(warnings)
        result["warnings"] = warnings
        result["reason_code"] = REASON_PROTECTION_WARNED
    result["message"] = message
    return result


def _fetch_head_protection(
    target_root: Path, pr_number: int, pr_data: Optional[Dict[str, Any]], mode: str,
) -> Tuple[Optional[Any], bool, Optional[Dict[str, Any]]]:
    """This PR's own ``branch_protection.yaml``, read at its head sha over the
    contents API in the target repo, in the same path order as main's.

    Returns ``(config, head_has_no_file, refusal)``: the parsed config, or
    ``head_has_no_file=True`` on a confirmed 404 on every path, or a NO-GO when
    the head sha is unknown or the file cannot be read or parsed. The caller
    decides what a missing file means; an unreadable one is never a GO.
    """
    head_sha = (pr_data or {}).get("headRefOid") or ""
    if not head_sha:
        return None, False, _no_go_protection(
            f"PR-head kon niet worden bepaald voor #{pr_number}: branch-protection-preflight niet toetsbaar",
            mode,
        )
    _, pr_yaml = _fetch_protection_yaml(target_root, head_sha)
    if pr_yaml.not_found:
        return None, True, None
    if pr_yaml.error:
        return None, False, _no_go_protection(
            f"branch-protection-YAML op de PR-head niet leesbaar: {pr_yaml.error}", mode,
        )
    try:
        return parse_protection_config(pr_yaml.text or ""), False, None
    except ProtectionConfigError as exc:
        return None, False, _no_go_protection(f"branch-protection-YAML op de PR-head ongeldig: {exc}", mode)


def _refuse_unaccepted_weakening(
    weak_fields: List[str], allow_weaken_reason: Optional[str], mode: str,
) -> Optional[Dict[str, Any]]:
    """The refusal for a weakening that ``--allow-weaken`` did not accept, or
    ``None`` when a non-empty reason accepts it. No flag and an empty reason
    are both a NO-GO: there is no silent bypass."""
    if allow_weaken_reason is None:
        return _no_go_protection(
            "deze PR verzwakt branch-protection t.o.v. main zonder --allow-weaken: "
            + ", ".join(weak_fields),
            mode,
        )
    reason = allow_weaken_reason.strip()
    if not reason:
        return {
            "verdict": "NO-GO",
            "message": "override zonder reden geweigerd: --allow-weaken vereist een niet-lege reden",
            "overridden": True,
            "override_reason": reason,
            "mode": mode,
        }
    return None


def _judge_ci_workflow_floor(
    result: Dict[str, Any],
    main_workflow: Optional[str],
    head_workflow: Optional[str],
    allow_weaken_reason: Optional[str],
) -> Dict[str, Any]:
    """The CI gate's floor under a GO that did not run the full step (d).

    ``enforcement: off`` and a project with no file on main skip the rest of the
    weakening check, but main's ``ci_workflow`` is what the CI gate asks of every
    later PR, so a PR that changes, adds or removes it chooses its own next
    check. That needs ``--allow-weaken "<reason>"`` whatever the mode
    (operator decision 2026-09-25, review B1/W1 on #1916). Returns ``result``
    unchanged, marked as overridden, or replaced by the refusal.
    """
    change = ci_workflow_change(main_workflow, head_workflow)
    if change is None:
        return result
    refusal = _refuse_unaccepted_weakening([change], allow_weaken_reason, result["mode"])
    if refusal is not None:
        return refusal
    reason = (allow_weaken_reason or "").strip()
    return {
        **result,
        "message": f"OVERRIDE: CI-workflow-wijziging geaccepteerd ({reason}): {change}; {result['message']}",
        "overridden": True,
        "override_reason": reason,
    }


def _judge_enforcement_off(
    pr_number: int,
    target_root: Path,
    main_path: str,
    main_workflow: Optional[str],
    *,
    pr_data: Optional[Dict[str, Any]],
    allow_weaken_reason: Optional[str],
) -> Dict[str, Any]:
    """``enforcement: off`` on main: no drift check and no weakening check, except
    the CI floor (:func:`_judge_ci_workflow_floor`). The head is read for that
    alone, and a head that cannot be read refuses: the door cannot say the PR
    leaves the workflow alone. A head without the file removes ``ci_workflow``."""
    pr_config, head_has_no_file, refusal = _fetch_head_protection(
        target_root, pr_number, pr_data, ENFORCEMENT_OFF,
    )
    if refusal is not None:
        return refusal
    result: Dict[str, Any] = {
        "verdict": "GO",
        "message": (
            f"branch-protection-toetsing staat uit (enforcement: off in {main_path} op main): "
            "alleen de CI-workflow getoetst"
        ),
        "mode": ENFORCEMENT_OFF,
        "reason_code": REASON_PROTECTION_OFF,
        "overridden": False,
        "override_reason": None,
    }
    head_workflow = None if head_has_no_file else pr_config.ci_workflow
    return _judge_ci_workflow_floor(result, main_workflow, head_workflow, allow_weaken_reason)


def _judge_project_without_protection_file(
    pr_number: int,
    target_root: Path,
    *,
    pr_data: Optional[Dict[str, Any]],
    allow_weaken_reason: Optional[str],
) -> Dict[str, Any]:
    """No ``branch_protection.yaml`` on main: a loud ``warn`` GO, nothing to check
    drift against. Onboarding stays free, with one exception: a PR that
    declares ``ci_workflow`` picks the check the CI gate asks of every later PR,
    and that needs ``--allow-weaken "<reason>"`` (the CI floor). The head is
    read for that, in the same path order; an unreadable head refuses."""
    searched = ", ".join(PROTECTION_YAML_SEARCH_PATHS)
    message = (
        f"geen branch_protection.yaml in {_target_label()}, niets te toetsen "
        f"(gezocht op main: {searched}): de merge gaat door zonder dat er iets is gecontroleerd"
    )
    pr_config, head_has_no_file, refusal = _fetch_head_protection(
        target_root, pr_number, pr_data, MISSING_FILE_ENFORCEMENT,
    )
    if refusal is not None:
        return refusal
    result: Dict[str, Any] = {
        "verdict": "GO",
        "message": message,
        "mode": MISSING_FILE_ENFORCEMENT,
        "reason_code": REASON_PROTECTION_FILE_MISSING,
        "warnings": [message],
        "overridden": False,
        "override_reason": None,
    }
    head_workflow = None if head_has_no_file else pr_config.ci_workflow
    return _judge_ci_workflow_floor(result, None, head_workflow, allow_weaken_reason)


_HEAD_MOVED_MARKERS = (
    "head branch is not up to date",
    "head branch was modified",
    "head was modified",
    "head changed",
    "head has changed",
)


def _is_head_moved_refusal(output: str) -> bool:
    """True when a failed ``gh pr merge`` refusal signals the PR head moved.

    ``gh`` surfaces the GitHub server's refusal text verbatim and has no stable
    exit-code vocabulary for a ``--match-head-commit`` mismatch, so this matches
    the phrasings GitHub emits when the head no longer equals the pinned commit.
    A non-match falls through to the raw error, never to a silent pass.
    """
    low = (output or "").lower()
    return any(marker in low for marker in _HEAD_MOVED_MARKERS)


def _head_moved_refusal_message(pr_number: int, head_sha: str, raw: str) -> str:
    """Explain a head-moved refusal as the gates working, not a crash."""
    return (
        f"merge van PR #{pr_number} geweigerd: de head van de branch is "
        f"verschoven na de goedkeuring (goedgekeurd op {head_sha}). "
        "Er is na de CI-/review-gate naar de branch gepusht; de gates moeten "
        "opnieuw draaien op de nieuwe head voordat deze PR gemerged mag worden. "
        f"gh: {raw}"
    )


def _repo_auto_merge_allowed() -> Optional[bool]:
    """Whether the repo has "Allow auto-merge" enabled — required for ``gh --auto``.

    Neither ``gh pr view`` nor ``gh repo view --json`` expose this setting; the
    REST repo object carries it as ``allow_auto_merge``, so it is queried via
    ``gh api``. Returns ``None`` when it could not be determined (``gh``
    failure, unparseable output) — the caller must treat that the same as
    "not available", never as "available": assuming availability is exactly
    OI-1386 (``--auto`` requested on a repo where the setting is off, and
    ``gh`` rejects the merge outright for it).
    """
    result = _gh(["api", "repos/{owner}/{repo}", "--jq", ".allow_auto_merge"])
    if result.returncode != 0:
        return None
    out = (result.stdout or "").strip().lower()
    if out == "true":
        return True
    if out == "false":
        return False
    return None


def _pr_actually_merged(pr_number: int) -> tuple[bool, str]:
    """Verify a PR is really merged — never trust a ``gh pr merge`` exit code alone.

    ``gh pr merge --auto`` exits 0 both when it merges immediately AND when it
    only *enables* auto-merge (the merge itself stays pending on required
    checks/reviews that have not landed yet). Both look identical on the exit
    code; only the PR's own state distinguishes them (OI-1399). An
    unqueryable PR state is treated as "not merged" — never a silent pass.
    """
    pr_data = _query_pr(pr_number)
    if pr_data is None:
        return False, (
            f"gh pr merge meldde succes voor #{pr_number}, maar de PR-state kon niet "
            "worden opgevraagd om dat te bevestigen: behandel dit als een mislukte merge"
        )
    state = (pr_data.get("state") or "").upper()
    if state == "MERGED":
        return True, ""
    return False, (
        f"gh pr merge meldde succes voor #{pr_number}, maar de PR staat nog op "
        f"state={state or 'onbekend'} (geen MERGED): vermoedelijk staat auto-merge nog "
        "te wachten op openstaande vereisten. Dit telt niet als een voltooide merge."
    )


def _do_merge(pr_number: int, method: str, head_sha: str = "") -> tuple[bool, str]:
    """Execute gh pr merge pinned to the approved head and return (success, error).

    ``head_sha`` is the exact commit the CI and review gates approved. It is
    passed as ``--match-head-commit`` so ``gh`` refuses to merge any other
    commit: a push to the branch after the gates ran moves the head, and the
    merge must then be refused (so the gates re-run) rather than silently merged.
    A head-moved refusal is reported as that — the system working — not as a
    generic ``gh`` failure.

    ``--auto`` is added only when the repo actually supports it
    (``_repo_auto_merge_allowed``) — see module docstring (OI-1386). A ``gh``
    exit 0 is not itself treated as success: the PR state is re-queried
    (``_pr_actually_merged``) and only ``state == "MERGED"`` counts (OI-1399).
    """
    method_flag = f"--{method}"
    args = ["pr", "merge", str(pr_number), method_flag]
    if head_sha:
        args += ["--match-head-commit", head_sha]
    if _repo_auto_merge_allowed():
        args = args + ["--auto"]

    result = _gh(args)
    if result.returncode != 0:
        raw = (result.stderr or result.stdout or "gh pr merge failed").strip()
        if head_sha and _is_head_moved_refusal(raw):
            return False, _head_moved_refusal_message(pr_number, head_sha, raw)
        return False, raw
    return _pr_actually_merged(pr_number)


#: ``pr_merged`` field naming a merge whose trees could not be read (DR-7,
#: requirement 9). Beside whatever the read did establish; an absent sha is
#: never written as an empty string or a zero sha.
MERGE_TREE_UNAVAILABLE = "merge_tree_unavailable"

#: Seconds the whole ``_merge_tree_record`` may take (DR-7, round 2). The
#: record sits between the confirmed merge and the binding ``pr_merged``
#: receipt, so evidence that may delay the receipt by minutes weakens the thing
#: it is meant to strengthen: one short deadline for every read it makes.
_MERGE_TREE_BUDGET_S = 20.0

#: Reason booked when the record's budget is spent before every read happened.
_MERGE_TREE_BUDGET_EXHAUSTED = "budget_exhausted"

#: The smallest timeout one read may still get. Below this the read is skipped
#: (the budget counts as spent) rather than started with less than a second.
_MERGE_TREE_MIN_TIMEOUT_S = 1.0


class _MergeTreeBudget:
    """One ``time.monotonic()`` deadline shared by every read of the record.

    ``next_timeout`` hands out the remaining time, never more; at most
    ``_MERGE_TREE_BUDGET_S`` and never below ``_MERGE_TREE_MIN_TIMEOUT_S`` —
    below that it returns ``None`` and spends the budget, so the remaining
    reads are skipped. ``run`` turns a ``subprocess.TimeoutExpired`` into a
    reason and spends the budget: the record is evidence about a merge that
    already happened, so a timeout can never escape as an exception.
    """

    def __init__(self, seconds: float = _MERGE_TREE_BUDGET_S) -> None:
        self._deadline = time.monotonic() + seconds
        self.exhausted = False

    def remaining(self) -> float:
        return self._deadline - time.monotonic()

    def next_timeout(self) -> Optional[float]:
        """The timeout for the next read, or ``None`` when the budget is spent."""
        if self.exhausted:
            return None
        remaining = self.remaining()
        if remaining < _MERGE_TREE_MIN_TIMEOUT_S:
            self.exhausted = True
            return None
        return remaining

    def run(
        self,
        call: Callable[..., subprocess.CompletedProcess[str]],
        args: List[str],
        label: str,
    ) -> Tuple[Optional[subprocess.CompletedProcess[str]], str]:
        """``(CompletedProcess, "")``, or ``(None, reason)`` when nothing may run."""
        timeout = self.next_timeout()
        if timeout is None:
            return None, f"{_MERGE_TREE_BUDGET_EXHAUSTED}: geen tijd meer voor {label}"
        try:
            return call(args, timeout=timeout), ""
        except subprocess.TimeoutExpired:
            self.exhausted = True
            return None, f"{_MERGE_TREE_BUDGET_EXHAUSTED}: {label} liep over zijn tijd"


def _git_in_target(
    args: List[str], timeout: Optional[float] = None,
) -> subprocess.CompletedProcess[str]:
    """Run one git command in the active merge target's checkout."""
    return subprocess.run(
        ["git", "-C", str(_target_root()), *args],
        capture_output=True, text=True, timeout=timeout, check=False,
    )


def _read_merge_commit(
    pr_number: int,
    gh: Callable[..., subprocess.CompletedProcess[str]],
    budget: _MergeTreeBudget,
) -> Tuple[str, str]:
    """The commit GitHub reports for the merge, as ``(sha, error)``.

    Fail-closed: a non-zero exit, unparseable JSON, a missing ``mergeCommit``
    or an empty ``oid`` each return a reason; only a non-empty oid is an answer.
    The read draws its timeout from the record's budget.
    """
    result, error = budget.run(
        gh, ["pr", "view", str(pr_number), "--json", "mergeCommit"], "gh pr view",
    )
    if error:
        return "", error
    if result.returncode != 0:
        raw = (result.stderr or result.stdout or "gh pr view failed").strip()
        return "", f"gh_error: {raw}"
    try:
        data = json.loads(result.stdout or "null")
    except json.JSONDecodeError:
        return "", "gh_error: mergeCommit-antwoord is geen JSON"
    merge_commit = data.get("mergeCommit") if isinstance(data, dict) else None
    sha = merge_commit.get("oid") if isinstance(merge_commit, dict) else None
    if not isinstance(sha, str) or not sha:
        return "", "gh_error: mergeCommit ontbreekt"
    return sha, ""


def _tree_of(
    sha: str,
    git: Callable[..., subprocess.CompletedProcess[str]],
    budget: _MergeTreeBudget,
    fetched: List[bool],
) -> Tuple[str, str]:
    """The tree of ``sha`` as ``(tree, error)``, fetching once per record.

    A squash commit lands on main, which the clone may not have fetched yet; one
    ``git fetch origin`` covers that. ``fetched`` is shared by both lookups of a
    record, so a record fetches at most once even when both shas are new. An
    unreadable tree is an error, never empty.
    """
    exists, error = budget.run(
        git, ["cat-file", "-e", f"{sha}^{{commit}}"], f"git cat-file {sha[:12]}",
    )
    if error:
        return "", error
    if exists.returncode != 0 and not fetched[0]:
        fetched[0] = True  # one fetch per record, whatever it finds
        _, error = budget.run(git, ["fetch", "--quiet", "origin"], "git fetch origin")
        if error:
            return "", error
    result, error = budget.run(
        git, ["rev-parse", f"{sha}^{{tree}}"], f"git rev-parse {sha[:12]}",
    )
    if error:
        return "", error
    if result.returncode != 0:
        raw = (result.stderr or result.stdout or "git rev-parse failed").strip()
        return "", f"git_error: {raw}"
    tree = (result.stdout or "").strip()
    if not tree:
        return "", "git_error: rev-parse gaf geen boom"
    return tree, ""


def _merge_tree_record(
    pr_number: int,
    tested_head: str,
    *,
    gh: Optional[Callable[..., subprocess.CompletedProcess[str]]] = None,
    git: Optional[Callable[..., subprocess.CompletedProcess[str]]] = None,
    budget: Optional[_MergeTreeBudget] = None,
) -> Dict[str, Any]:
    """What landed on main versus what the gates tested (DR-7, requirement 9).

    ``tree_equal`` is written only when both trees were actually read, so
    "unknown" never reads as "equal". The merge already happened and cannot be
    undone: nothing here refuses or changes an exit code — what could be read is
    booked and ``merge_tree_unavailable`` names the reason for what could not.
    ``tested_head`` is the head ``gh pr merge`` was pinned to; without it there
    is no tested tree, recorded explicitly rather than silently omitted.

    The whole record has one short budget (``_MERGE_TREE_BUDGET_S``), shared by
    every ``gh``/``git`` call: each gets the remaining time as its timeout, and
    once it is spent the remaining reads are skipped and named
    ``budget_exhausted``. A ``subprocess.TimeoutExpired`` is a reason, never an
    exception that escapes.

    ``gh``/``git`` are the narrow seam the tests drive; the defaults are this
    module's ``_gh`` (active target) and ``_git_in_target``.
    """
    gh_runner = _gh if gh is None else gh
    git_runner = _git_in_target if git is None else git
    if not tested_head:
        return {MERGE_TREE_UNAVAILABLE: "no_tested_head"}
    record: Dict[str, Any] = {"tested_head": tested_head}
    reasons: List[str] = []
    budget = budget or _MergeTreeBudget()  # the caller's, when it reads more after this record
    fetched = [False]  # shared by both lookups: at most one fetch per record
    try:
        merge_sha, error = _read_merge_commit(pr_number, gh_runner, budget)
        if error:
            reasons.append(error)
        else:
            record["merge_sha"] = merge_sha
            merged_tree, error = _tree_of(merge_sha, git_runner, budget, fetched)
            if error:
                reasons.append(error)
            else:
                record["merged_tree"] = merged_tree
        tested_tree, error = _tree_of(tested_head, git_runner, budget, fetched)
        if error:
            reasons.append(error)
        else:
            record["tested_tree"] = tested_tree
    except Exception as exc:  # vnx-silent-except: the merge is irreversible; this record is evidence only and must never refuse it (DR-7)
        reasons.append(f"lookup_error: {exc}")
    if "merged_tree" in record and "tested_tree" in record:
        record["tree_equal"] = record["merged_tree"] == record["tested_tree"]
    if reasons:
        record[MERGE_TREE_UNAVAILABLE] = "; ".join(reasons)
    return record


def _merge_result_after_merge(
    pr_number: int, merge_method: str, gates: Optional[list[Dict[str, Any]]], merged: Dict[str, Any], budget: _MergeTreeBudget,
) -> Dict[str, Any]:
    """The ``merge_result`` receipt field with what landed (ADR-109 decision 4); empty without a real pass. Refuses nothing."""
    record = _merge_result_record(gates or []) or {}
    seen = record.get("evidence")
    if not isinstance(seen, dict) or (record.get("verdict"), seen.get("state")) != ("GO", "pass") or record.get("reason_code"):
        return {}

    def git(*args: str) -> str:
        done, error = budget.run(_git_in_target, list(args), f"git {args[0]}")
        if error or done is None or done.returncode != 0:
            raise Unread(error or f"git {args[0]} failed")
        return done.stdout

    field = {**seen, **read_landed(seen, merged, merge_method, git), **read_own_test(seen, pr_number, active_store, git)}
    if field.get("tree") == "other":
        field["blocker"] = _file_untested_tree_blocker(pr_number, merged["merge_sha"])
    if field["test_command_changed"] is True:
        with contextlib.suppress(OSError, ValueError):
            print(f"NOTE: PR #{pr_number} changes what decides its own test (merge_result)")
    return field


def _file_untested_tree_blocker(pr: int, merge_sha: str) -> str:
    """One blocker per merge commit for a tree that nobody tested; its id, or why it was not written."""
    details = (f"Merge commit {merge_sha} of PR #{pr} has another tree than the tested merge result. Test it: "
               f"git worktree add --detach <dir> {merge_sha}, then in <dir>: vnx pre-push-check --base {merge_sha}^1")
    try:
        from open_items_manager import add_item_programmatic
        item_id, _created = add_item_programmatic(
            title=f"PR #{pr}: main holds a tree that nobody tested", severity="blocker", dispatch_id="merge-result",
            details=details, source="pr_merge_door", **{"dedup_key": f"merge-result-tree:{pr}:{merge_sha}"})
    except Exception as exc:  # vnx-silent-except: the merge is done; the line below and the receipt name it
        item_id = f"not_written: {type(exc).__name__}"
    with contextlib.suppress(OSError, ValueError):
        print(f"BLOCKER ({item_id}): {details}", file=sys.stderr)
    return item_id


def _emit_receipt(
    *,
    pr_number: int,
    dispatch_id: str,
    merge_method: str,
    pr_title: str,
    branch: str,
    pr_id: str = "",
    pr_id_resolution: str = "",
    receipts_file: Optional[str] = None,
    contract_invalid_override: Optional[Dict[str, Any]] = None,
    preflight_gates: Optional[list[Dict[str, Any]]] = None,
    review_seats: Optional[Dict[str, Any]] = None,
    shadow_seat_rule: Optional[Dict[str, Any]] = None,
    door_check: Optional[Dict[str, Any]] = None,
    merge_tree: Optional[Dict[str, Any]] = None,
    main_admission: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Write pr_merged receipt to t0_receipts.ndjson with dual-scheme linkage.

    Dual-scheme: pr_number (GitHub numeric) + pr_id (internal PR-N/PR-LABEL).
    pr_id_resolution='unmatched' when no internal label could be derived.

    ``contract_invalid_override`` (Golf B, B7): the audit field stamped onto
    this receipt when ``--override-contract-invalid`` was used to bypass a
    contract_invalid latest receipt — ``{"flag": "--override-contract-invalid",
    "reason": <str>}``. ``None`` (the normal case) omits the field entirely.

    ``preflight_gates`` (Golf Bx, D3): the preflight verdicts that
    approved this merge, on THIS receipt rather than in a second gate
    registration beside it — one merge, one evidence record.

    The key is written ALWAYS, never omitted. Omitting it on a caller that ran
    no gates gave the absence three readings at once — a merge from before this
    field existed, a caller that skipped the door, and an empty list — over a
    ledger holding ~23k older ``pr_merged`` lines that carry none of it. That
    is the same argument ``VERDICT_NOT_EVALUATED`` exists for, applied to the
    list itself instead of only to entries inside it. A gateless caller gets
    the full ledger with every verdict ``not_evaluated`` and
    ``GATES_NOT_RUN_MESSAGE`` as the reason, so a reader sees one uniform shape
    and field-presence alone separates a post-D3 receipt from a pre-D3 one.

    ``review_seats`` (OI-2058, R5b) is the seat rule the review preflight
    judged the merge under. Written always, for the same reason: track closure
    reads its presence to tell a merge under the seat rule from one before it,
    so a caller that ran no gate records ``verdict: not_evaluated`` and no
    seats rather than nothing.

    ``shadow_seat_rule`` (track tweede-stoel-op-signaal, PR 2) is the shadow
    reading the door computed next to that seat record. Written only when the
    door supplied one; a direct caller that ran no door omits it rather than
    claiming a shadow it never computed.

    ``main_admission`` (ADR-073) is written always too: a caller that ran no
    ``main`` preflight records ``verdict: not_evaluated``.

    ``door_check`` (deur D4, ADR-061 contract (c)) is written always, like
    ``preflight_gates``: a caller without the door records ``not_evaluated``.
    This receipt follows a confirmed merge only, so ``merge_outcome`` is ``merged``.

    ``merge_tree`` (DR-7, requirement 9) is the merge-tree record
    ``_merge_tree_record`` computed after the merge: ``merge_sha``,
    ``merged_tree``, ``tested_head``, ``tested_tree``, ``tree_equal`` and, when
    something could not be read, ``merge_tree_unavailable``. The five are
    optional fields on this same receipt — no new ``event_type``, no new
    receipt kind — and a caller that passes nothing (backfill, a direct
    ``_emit_receipt``) writes exactly the keys it wrote before.
    """
    kwargs: Dict[str, Any] = {
        "pr_number": pr_number,
        "conclusion": "merged",
        "merge_method": merge_method,
        "pr_title": pr_title,
        "branch": branch,
    }
    if pr_id:
        kwargs["pr_id"] = pr_id
    elif pr_id_resolution:
        kwargs["pr_id_resolution"] = pr_id_resolution
    kwargs.update(merge_identity(dispatch_id, receipts_file))
    if contract_invalid_override:
        kwargs["contract_invalid_override"] = contract_invalid_override
    kwargs["preflight_gates"] = preflight_gates or _preflight_ledger(
        [], unevaluated_message=GATES_NOT_RUN_MESSAGE,
    )
    kwargs["pr_size"] = _pr_size_receipt_field(kwargs["preflight_gates"])  # ADR-088: written always
    kwargs.update(_optional_evidence(preflight_gates))
    kwargs["review_seats"] = review_seats or _unjudged_seats_record(pr_number, "", "not_evaluated")
    if shadow_seat_rule is not None:
        kwargs["shadow_seat_rule"] = shadow_seat_rule
    if merge_tree:
        kwargs.update(merge_tree)
    kwargs["main_admission"] = main_admission or dict(MAIN_ADMISSION_NOT_EVALUATED)
    door = door_check or _door_check_block(DOOR_STATE_NOT_EVALUATED, "")
    kwargs["door_check"] = dict(door, merge_outcome=MERGE_MERGED)
    return emit_governance_receipt(
        "pr_merged",
        receipt_kind="state_mutation",
        status="success",
        terminal="T0",
        source="pr_merge",
        receipts_file=receipts_file,
        **kwargs,
    )


def _emit_refusal_receipt(
    *,
    pr_number: int,
    dispatch_id: str,
    preflight_gates: list[Dict[str, Any]],
    refused_by: str,
    head_sha: str = "",
    receipts_file: Optional[str] = None,
    door_check: Optional[Dict[str, Any]] = None,
    main_admission: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Write the ``pr_merge_refused`` receipt for a merge the door refused.

    ``main_admission`` (ADR-073) is written always: ``verdict: not_evaluated``
    when the refusal came before the ``main`` preflight.

    ``door_check`` (ADR-061 contract (c)) is written always: ``not_evaluated``
    when the refusal came before the door preflight, the permit with its
    revocation when the door published and the merge did not happen.

    Its OWN event_type, not a ``pr_merged`` with ``conclusion: "refused"`` —
    see the module docstring for the six readers that filter on the literal
    ``pr_merged`` and would each count a refusal as a merge.

    ``status="blocked"`` is taken from the canonical vocabulary in
    ``event_outcome_semantics`` (a governed failure literal) rather than a new
    literal like "refused": a status this ledger has never seen is refused by
    ``resolve_status_category`` on the write side, and adding one is a
    fleet-wide vocabulary change, not a merge-door change.
    ``receipt_kind="state_mutation"`` matches the ``pr_merged`` sibling — the
    merge door's attempt to mutate main, here with its outcome being "no".

    ``commit_sha`` and ``gate`` carry ADR-038 outcome identity. That ADR
    identifies an outcome by
    ``(dispatch_id, event_type, status, commit_sha, gate, pr_number)``
    (``outcome_identity.OUTCOME_ID_FIELDS``) and dedups against a durable index
    spanning the WHOLE ledger, not a time window. This receipt first shipped
    carrying only ``head_sha`` and ``refused_by`` — neither is in that tuple —
    with a constant ``status="blocked"``, so every refusal of one PR under one
    dispatch collapsed onto a single identity and ``_write_receipt_under_lock``
    dropped all but the first. Measured on an isolated ledger: a CI refusal on
    head aaa111 appended, a branch-protection refusal on head bbb222 returned
    ``duplicate``, one line total.

    ``commit_sha`` repeats ``head_sha`` deliberately rather than replacing it.
    ``head_sha`` is this record's own field, asserted by the D3 tests and
    echoed in the CLI's JSON; ``commit_sha`` is the fleet-canonical name that
    ``closure_verifier``, ``gate_recorder``, ``receipt_provenance`` and
    ``forge_gate_publisher`` already read, and the name ADR-038 hashes.

    ``gate`` is stamped ONLY alongside a real dispatch_id, and that condition
    is load-bearing in both directions. ``ghost_receipt_filter.is_gate_event``
    treats ANY non-empty ``gate`` as a headless gate event, and
    ``should_route_to_gate_stream`` then diverts the receipt to
    ``gate_events.ndjson`` whenever the dispatch_id is a ghost value — and
    ``""`` is one, which is exactly what ``_lookup_dispatch_id_by_pr_number``
    returns on a miss. Stamping it unconditionally would push the least
    traceable refusals straight out of the ledger this record exists to land
    in (measured: reroute False today, True with an unconditional ``gate``).
    Nothing is lost by the condition: ADR-038's durable check only runs when
    ``has_outcome_identity`` sees a real dispatch_id, so ``gate`` adds
    discrimination in precisely the case where discrimination is consulted.
    ``refused_by`` carries the same gate name unconditionally for readers.
    """
    kwargs: Dict[str, Any] = {
        "pr_number": pr_number,
        "conclusion": "refused",
        "refused_by": refused_by,
        "preflight_gates": preflight_gates,
        **_optional_evidence(preflight_gates),
        "pr_size": _pr_size_receipt_field(preflight_gates),
        "head_sha": head_sha or "",
        "commit_sha": head_sha or "",
        "main_admission": main_admission or dict(MAIN_ADMISSION_NOT_EVALUATED),
        "door_check": door_check or _door_check_block(DOOR_STATE_NOT_EVALUATED, head_sha),
    }
    if dispatch_id:
        kwargs["dispatch_id"] = dispatch_id
        kwargs["gate"] = refused_by
    return emit_governance_receipt(
        "pr_merge_refused",
        receipt_kind="state_mutation",
        status="blocked",
        terminal="T0",
        source="pr_merge",
        receipts_file=receipts_file,
        **kwargs,
    )


def _refuse_merge(
    *,
    pr_number: int,
    dispatch_id: str,
    gate_name: str,
    gate: Dict[str, Any],
    evaluated: list[Dict[str, Any]],
    head_sha: str,
    json_output: bool,
    json_key: str,
    dry_run: bool,
    receipts_file: Optional[str] = None,
    door_check: Optional[Dict[str, Any]] = None,
    main_admission: Optional[Dict[str, Any]] = None,
) -> int:
    """Record a refused merge and return the CLI's exit code.

    Called from every one of the NO-GO branches in ``main()``; each of
    them still does its own ``return`` on the value this produces, so the
    short-circuit is untouched — this function never runs a gate.

    Writing the record must not be able to turn a refusal into a crash: a
    failing emit is reported loudly on stderr and the refusal still exits
    EXIT_ERROR. The receipt's status travels back in the JSON payload so an
    unwritten record is visible to a machine reader too, not just in the log.

    ``duplicate`` stays inside ``_RECEIPT_OK_STATUSES`` here, and that is a
    decision rather than an oversight. Before ADR-038 identity was stamped on
    this receipt (see ``_emit_refusal_receipt``), ``duplicate`` was reachable
    for any second refusal of the same PR and meant "an unrelated earlier
    refusal swallowed this one" — a silent evidence loss that the OK-list was
    hiding. With ``commit_sha`` and ``gate`` on the tuple it is reachable only
    when dispatch_id, PR, gate, head AND status are all identical, i.e. the
    operator re-ran the door and got the very same refusal back. The ledger
    already holds a byte-equivalent evidence line for that outcome, so ADR-038
    suppressing the copy is the correct one-outcome-one-line behaviour and not
    a fault to warn about. It remains visible to a machine reader either way:
    ``refusal_receipt_status`` reports it verbatim in the JSON payload.
    """
    ledger = _preflight_ledger(evaluated, refused_by=gate_name)
    door_check = door_check or _door_check_block(DOOR_STATE_NOT_EVALUATED, head_sha)

    receipt_status = "skipped: dry-run"
    if not dry_run:
        receipt_status = _write_refusal_receipt(
            pr_number=pr_number, dispatch_id=dispatch_id, gate_name=gate_name, ledger=ledger,
            head_sha=head_sha, door_check=door_check, receipts_file=receipts_file,
            main_admission=main_admission,
        )

    if json_output:
        print(json.dumps({
            "success": False,
            "pr_number": pr_number,
            "error": gate["message"],
            json_key: gate,
            "refused_by": gate_name,
            "preflight_gates": ledger,
            "main_admission": main_admission or dict(MAIN_ADMISSION_NOT_EVALUATED),
            "door_check": door_check,
            "refusal_receipt_status": receipt_status,
            "target_repo": _ACTIVE_TARGET.repo if _ACTIVE_TARGET is not None else "",
        }, indent=2))
    else:
        print(f"NO-GO: {gate['message']}", file=sys.stderr)
    return EXIT_ERROR


def _write_refusal_receipt(
    *, pr_number: int, dispatch_id: str, gate_name: str, ledger: list[Dict[str, Any]],
    head_sha: str, door_check: Dict[str, Any], receipts_file: Optional[str] = None,
    main_admission: Optional[Dict[str, Any]] = None,
) -> str:
    """Write ``pr_merge_refused`` and return its append status; a failed write is reported, never raised."""
    resolved_dispatch_id = dispatch_id or _lookup_dispatch_id_by_pr_number(pr_number)
    try:
        receipt = _emit_refusal_receipt(
            pr_number=pr_number, dispatch_id=resolved_dispatch_id, preflight_gates=ledger,
            refused_by=gate_name, head_sha=head_sha, receipts_file=receipts_file, door_check=door_check,
            main_admission=main_admission,
        )
        receipt_status = (receipt or {}).get("append_status", "unknown")
    # Broad by intent: a failed record must never mask the refusal itself.
    except Exception as exc:
        receipt_status = f"error: {exc}"
    if receipt_status not in _RECEIPT_OK_STATUSES:
        print(
            f"WARN: PR #{pr_number} was refused by the {gate_name} preflight, but the "
            f"pr_merge_refused record did NOT land (append_status={receipt_status!r}). "
            f"The refusal itself stands; only its audit-trail evidence is missing.",
            file=sys.stderr,
        )
    return receipt_status


def _write_merged_receipt(result: Dict[str, Any], **fields: Any) -> None:
    """Write the binding ``pr_merged`` receipt for a merge that happened; its outcome lands on ``result``.

    OI-1518: a merge whose proof could not be written must NOT exit 0. Two failure
    shapes both land here: ``_emit_receipt`` raising an ``Exception``, and
    ``_emit_receipt`` returning an ``append_status`` that is not a recognized success
    value (including a missing key -> ``"unknown"`` default). Both set
    ``receipt_ok=False`` so the CLI exits non-zero.
    """
    pr_number = fields["pr_number"]
    try:
        receipt = _emit_receipt(**fields)
        append_status = (receipt or {}).get("append_status", "unknown")
        result["receipt_status"] = append_status
        result["receipt_ok"] = append_status in _RECEIPT_OK_STATUSES
        if not result["receipt_ok"]:
            print(
                f"FATAL: merge happened for PR #{pr_number} but the receipt did NOT "
                f"land (append_status={append_status!r}). The merge on GitHub is "
                f"irreversible. Re-run `python3 scripts/pr_merge.py --pr {pr_number}` "
                f"after fixing the receipts file so the audit-trail evidence is captured.",
                file=sys.stderr,
            )
    except Exception as exc:
        result["receipt_status"] = f"error: {exc}"
        result["receipt_ok"] = False
        print(
            f"FATAL: merge happened for PR #{pr_number} but the receipt could NOT be "
            f"written: {exc}. The merge on GitHub is irreversible. Re-run "
            f"`python3 scripts/pr_merge.py --pr {pr_number}` after fixing the error "
            f"so the audit-trail evidence is captured.",
            file=sys.stderr,
        )


def _emit_register_event(
    *,
    pr_number: int,
    dispatch_id: str,
    merge_method: str,
) -> bool:
    """Write pr_merged event to dispatch_register.ndjson. Best-effort, never raises."""
    try:
        from dispatch_register import append_event
        return append_event(
            "pr_merged",
            pr_number=pr_number,
            dispatch_id=dispatch_id or "",
            terminal="T0",
            extra={"merge_method": merge_method, "conclusion": "merged"},
        )
    except Exception:
        return False


def _branch_overlaps(pr_number: int, branch: str) -> list[Dict[str, Any]]:
    """OI-1091: other OPEN dispatch branches touching the files of ``branch``; ``[]`` when unreadable.

    Best-effort by contract: a git/network failure degrades to no warning,
    never to a blocked merge.
    """
    try:
        from file_scope_overlap import warn_overlaps
        return warn_overlaps(branch, repo=_target_root())
    except Exception as exc:  # noqa: BLE001 — an overlap check must never block a merge
        log.warning("file-scope overlap check failed for PR #%s: %s", pr_number, exc)
        return []


def _book_confirmed_merge(
    result: Dict[str, Any],
    *,
    pr_number: int,
    dispatch_id: str,
    merge_method: str,
    head_sha: str,
    receipts_file: Optional[str],
    contract_invalid_override: Optional[Dict[str, Any]],
    preflight_gates: Optional[list[Dict[str, Any]]],
    review_seats: Optional[Dict[str, Any]],
    shadow_seat_rule: Optional[Dict[str, Any]],
    door_check: Optional[Dict[str, Any]],
    main_admission: Optional[Dict[str, Any]] = None,
) -> None:
    """Record a merge GitHub already confirmed: merge-tree record, receipt, register event.

    Runs only after a confirmed merge (and after ``on_merged``), never on a
    dry run or a failed merge. It fills ``result`` in place: ``merge_tree``,
    ``dispatch_id``, ``receipt_*`` and ``register_ok``. None of it can refuse
    or undo a merge that already happened.
    """
    # DR-7 (requirement 9): which commit and which tree landed on main, next to
    # the head the gates tested. Evidence only — it can never refuse a merge
    # that already happened, and every unreadable part is named on the record.
    budget = _MergeTreeBudget()  # one for all reads: the main lock is held
    result["merge_tree"] = _merge_tree_record(pr_number, head_sha, budget=budget)
    landed = _merge_result_after_merge(pr_number, merge_method, preflight_gates, result["merge_tree"], budget)

    # Derive internal PR-N label from title for dual-scheme receipt
    pr_id = _extract_pr_id(result["pr_title"] or result["branch"])
    if not dispatch_id:
        dispatch_id = _lookup_dispatch_id_by_pr_number(pr_number)
    result["dispatch_id"] = dispatch_id

    # Emit receipt to t0_receipts.ndjson (binding, OI-1518: see _write_merged_receipt).
    # The register event after it stays best-effort and is not touched.
    _write_merged_receipt(
        result, pr_number=pr_number, dispatch_id=dispatch_id, merge_method=merge_method,
        pr_title=result["pr_title"], branch=result["branch"],
        pr_id=pr_id or "", pr_id_resolution="" if pr_id else "unmatched",
        receipts_file=receipts_file,
        contract_invalid_override=contract_invalid_override,
        preflight_gates=preflight_gates,
        review_seats=review_seats or _unjudged_seats_record(pr_number, head_sha, "not_evaluated"),
        shadow_seat_rule=shadow_seat_rule, door_check=door_check,
        merge_tree=dict(result["merge_tree"], **({"merge_result": landed} if landed else {})), main_admission=main_admission,
    )

    # Emit event to dispatch_register.ndjson (best-effort)
    result["register_ok"] = _emit_register_event(
        pr_number=pr_number,
        dispatch_id=dispatch_id,
        merge_method=merge_method,
    )


def merge_pr(
    pr_number: int,
    *,
    dispatch_id: str = "",
    merge_method: str = "squash",
    dry_run: bool = False,
    receipts_file: Optional[str] = None,
    head_sha: str = "",
    pr_data: Optional[Dict[str, Any]] = None,
    contract_invalid_override: Optional[Dict[str, Any]] = None,
    preflight_gates: Optional[list[Dict[str, Any]]] = None,
    review_seats: Optional[Dict[str, Any]] = None,
    shadow_seat_rule: Optional[Dict[str, Any]] = None,
    door_check: Optional[Dict[str, Any]] = None,
    on_merged: Optional[Callable[[], None]] = None,
    main_admission: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Merge a PR and emit audit trail.

    ``main_admission`` (ADR-073) is the ``main`` preflight's admission record,
    forwarded onto the ``pr_merged`` receipt; ``None`` records ``not_evaluated``.

    ``door_check`` (deur D4) is the door preflight's permit record, forwarded
    onto the ``pr_merged`` receipt; ``None`` records ``not_evaluated``.
    ``on_merged`` is called once, the moment GitHub confirmed the merge and before
    any bookkeeping (receipt, register event): the door's guard ends there, so an
    exception in that bookkeeping never revokes the permit (deur D4, round 3).

    ``contract_invalid_override`` (Golf B, B7): forwarded verbatim onto the
    ``pr_merged`` receipt's ``contract_invalid_override`` field when set —
    see ``_emit_receipt`` and ``_run_contract_invalid_gate``. ``None``
    (default) omits the field, matching a merge whose contract_invalid gate
    was never overridden.

    ``preflight_gates`` (Golf Bx, D3): the preflight verdicts ``main()``
    collected on the way here, forwarded onto the ``pr_merged`` receipt.
    ``None`` (default) omits the field for callers that never ran the gates.

    ``review_seats`` (OI-2058, R5b): the seat record the review preflight
    returned, forwarded onto the ``pr_merged`` receipt. ``None`` records
    ``verdict: not_evaluated`` for the head merged. ``shadow_seat_rule``
    (track tweede-stoel-op-signaal, PR 2) is the shadow rule the door computed
    beside it; it is forwarded only when given, and no reader decides by it.

    ``head_sha`` is the exact commit the gates approved; it is threaded into
    ``gh pr merge --match-head-commit`` so the merge refuses any other commit.
    It is established once by ``_run_ci_gate`` and must not be re-fetched here
    (a second fetch would be a second source for the same identity). Empty
    (default) preserves the pre-pinning behavior for callers that never ran a
    gate.

    ``pr_data`` lets the caller pass PR metadata it already fetched (``main()``
    already has it from ``_run_ci_gate``) so this does not re-query ``gh`` a
    third time per invocation for the same PR just to read title/branch.
    ``None`` (default) preserves the previous self-fetching behavior for
    callers that never ran a gate.

    Returns a dict with keys: success, pr_number, dispatch_id, merge_method,
    pr_title, branch, receipt_status, receipt_ok, register_ok, error, and —
    after a confirmed merge — ``merge_tree`` (DR-7: what landed on main versus
    what the gates tested; never a refusal, see ``_merge_tree_record``).

    ``success`` means "the merge happened on GitHub" — it is NOT the CLI
    verdict. A merge whose receipt could not be written has ``success=True``
    but ``receipt_ok=False``, and the CLI exits non-zero (OI-1518). Use
    ``receipt_ok`` to know whether the binding audit-trail evidence landed.
    """
    result: Dict[str, Any] = {
        "success": False,
        "pr_number": pr_number,
        "dispatch_id": dispatch_id,
        "merge_method": merge_method,
        "pr_title": "",
        "branch": "",
        "receipt_status": None,
        "receipt_ok": False,
        "register_ok": False,
        "error": "",
        "dry_run": dry_run,
        "overlaps": [],
        "shadow_seat_rule": shadow_seat_rule,
    }

    # PR metadata for the receipt (title/branch). Reuse what the caller
    # already fetched when given; otherwise fetch it here (pre-pinning
    # behavior for callers that never ran a gate).
    if pr_data is None:
        pr_data = _query_pr(pr_number)
    if pr_data:
        result["pr_title"] = pr_data.get("title", "")
        result["branch"] = pr_data.get("headRefName", "")

    # OI-1091: warn (never block) when another OPEN dispatch branch touches the same files as
    # the branch being merged. Best-effort; a git/network failure degrades to no warning.
    # OI-1641: the scan itself is now bounded (one bulk fetch + one bulk gh lookup instead of a
    # fetch/gh-call per branch, plus a per-command timeout and a wall-clock scan ceiling) so it
    # can no longer turn into minutes of serial network round-trips on every merge.
    if result["branch"]:
        result["overlaps"] = _branch_overlaps(pr_number, result["branch"])

    if dry_run:
        result.update(success=True, error="dry_run: no merge executed")
        print(f"[dry-run] Would merge PR #{pr_number} via {merge_method}")
        if dispatch_id:
            print(f"[dry-run] dispatch_id: {dispatch_id}")
        return result

    # Execute the merge, pinned to the head the gates approved.
    ok, err = _do_merge(pr_number, merge_method, head_sha)
    if not ok:
        result["error"] = err
        print(f"ERROR: gh pr merge failed for #{pr_number}: {err}", file=sys.stderr)
        return result

    result["success"] = True
    if on_merged is not None:
        on_merged()  # deur D4: confirmed before any bookkeeping, so nothing below can revoke the permit

    _book_confirmed_merge(
        result, pr_number=pr_number, dispatch_id=dispatch_id, merge_method=merge_method,
        head_sha=head_sha, receipts_file=receipts_file,
        contract_invalid_override=contract_invalid_override,
        preflight_gates=preflight_gates, review_seats=review_seats,
        shadow_seat_rule=shadow_seat_rule, door_check=door_check, main_admission=main_admission,
    )

    return result


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Merge a PR and emit pr_merged receipt + register event")
    parser.add_argument("--override-stability", default=None, help="Escape hatch (ADR-129): merge past a NO-GO of test_stability, "
                        "with this required reason (empty is refused). Covers ONLY that preflight; no other flag opens it.")
    parser.add_argument("--pr", type=int, required=True, help="GitHub PR number")
    parser.add_argument(
        "--dispatch-id", default="",
        help="Dispatch-ID to link this merge to a receipt chain",
    )
    parser.add_argument("--head", default=None, help="The full commit that was accepted: refuse when the head is another one")
    merge_group = parser.add_mutually_exclusive_group()
    merge_group.add_argument("--squash", dest="merge_method", action="store_const", const="squash", default=None)
    merge_group.add_argument("--rebase", dest="merge_method", action="store_const", const="rebase")
    merge_group.add_argument("--merge", dest="merge_method", action="store_const", const="merge")
    parser.add_argument("--dry-run", action="store_true", help="Skip merge and receipt write")
    parser.add_argument(
        "--override-reason", default=None,
        help="Escape hatch: skip the CI gate with this required reason (empty is refused). Never opens merge_result.",
    )
    parser.add_argument(
        "--override-contract-invalid", default=None,
        help="Escape hatch (golf B, B7): accept a dispatch whose latest receipt is "
             "contract_invalid, with this required reason (empty is refused). Separate "
             "from --override-reason. Covers ONLY that refusal: an unreadable ledger "
             "or an unresolvable dispatch_id stands regardless of this flag.",
    )
    parser.add_argument(
        "--override-main", default=None,
        help="Escape hatch (ADR-073): merge past a NO-GO of the main-window preflight (a red, "
             "unmeasurable or full window), with this required reason (empty is refused). "
             "Covers ONLY that preflight; --override-reason does not.",
    )
    parser.add_argument(
        "--override-morning-pause", default=None,
        help="Escape hatch (ADR-095): merge past the morning pause, with the reason "
             "revert_or_fix_forward or another non-empty operator reason (empty is refused). "
             "Covers ONLY that preflight; every override is a line in morning_round.ndjson.",
    )
    parser.add_argument(
        "--allow-weaken", default=None,
        help="Escape hatch (golf B, B1): accept a PR that weakens the project's "
             "branch_protection.yaml relative to main (a lowered check, or a lowered "
             "enforcement), with this required reason (empty is refused). No other "
             "override applies to this gate.",
    )
    parser.add_argument(
        "--override-b3", action="store_true",
        help="R1: let the codex seat of a PR at the B3 cap count at this merge, with --reason "
             "(empty is refused). Also read from VNX_OVERRIDE_B3=1 plus VNX_OVERRIDE_B3_REASON "
             "(the flag wins). Every PASS must still be in the round ledger; the reason and "
             "its carrier (flag/env) land in the pr_merged receipt.",
    )
    parser.add_argument("--reason", default=None, help="The reason for --override-b3 (required with it)")
    parser.add_argument("--json", action="store_true", help="Output result as JSON")
    args = parser.parse_args(argv)
    if args.reason is not None and not args.override_b3:
        parser.error("--reason only applies to --override-b3")
    return _run_with_target(args)


def _run_with_target(args: argparse.Namespace) -> int:
    """Decide the merge target once, run the door against it, then let it go.

    The target is the project the merge is FOR (``merge_target``); it is decided
    here, before any gate runs, so the CI gate, the ADR gate, the branch-protection
    gate and the ``gh pr merge`` all read the same one, and named on the first
    line of the output. A target that cannot be established is a refusal recorded
    against the first preflight: a door that cannot say which repo it is judging
    must not judge.
    """
    global _ACTIVE_TARGET, _PROTECTION_READS
    try:
        target = resolve_merge_target(ENGINE_ROOT)
    except MergeTargetError as exc:
        gate = {
            "verdict": "NO-GO",
            "message": f"doelrepo kon niet worden bepaald: {exc}: deze merge is niet toetsbaar",
            "overridden": False,
            "override_reason": None,
        }
        return _refuse_merge(
            pr_number=args.pr,
            dispatch_id=args.dispatch_id or "",
            gate_name="ci",
            gate=gate,
            evaluated=[_preflight_record("ci", gate)],
            head_sha="",
            json_output=args.json,
            json_key="ci_gate",
            dry_run=args.dry_run,
        )
    _ACTIVE_TARGET, _PROTECTION_READS = target, {}
    try:
        # On stderr under --json: a refusal at the first gate leaves stdout as
        # nothing but the JSON object, and consumers parse it that way. The
        # repo is in that object as ``target_repo`` either way.
        print(f"doelrepo: {target.repo}", file=sys.stderr if args.json else sys.stdout)
        return _run_door(args)
    finally:
        _ACTIVE_TARGET, _PROTECTION_READS = None, None


def _door_refuser(
    args: argparse.Namespace, evaluated: list[Dict[str, Any]], head_sha: str,
    main_admission: Optional[Dict[str, Any]] = None,
) -> Callable[..., int]:
    """The door's ``refuse(gate_name, gate_result, json_key, door_check=None)``, bound to one run's state.

    Every preflight NO-GO goes through it, so the ledger it names, the head it
    pins and the CLI shape it answers in stay those of the door that decided
    the refusal. Only the door preflight passes its own ``door_check``.
    ``main_admission`` is read at refusal time: it stays empty (``not_evaluated``
    on the receipt) until the ``main`` preflight has filled it.
    """
    def refuse(
        gate_name: str, gate_result: Dict[str, Any], json_key: str,
        door_check: Optional[Dict[str, Any]] = None,
    ) -> int:
        return _refuse_merge(
            pr_number=args.pr,
            dispatch_id=args.dispatch_id or "",
            gate_name=gate_name,
            gate=gate_result,
            evaluated=evaluated,
            head_sha=head_sha,
            json_output=args.json,
            json_key=json_key,
            dry_run=args.dry_run,
            door_check=door_check,
            main_admission=main_admission,
        )

    return refuse


# ---------------------------------------------------------------------------
# The door permit (deur D4, ADR-061 §3-§5): publish, read back, revoke, record
# ---------------------------------------------------------------------------


def _door_check_block(state: str, head_sha: str, **fields: Any) -> Dict[str, Any]:
    """``door_check`` as ADR-061 contract (c) defines it, with every key on every record.

    Where nothing was published the keys are there with ``None``/``False``. ADR-061
    §4 writes the ``not_required`` block as ``{"schema": 1, "state": "not_required"}``;
    this is that block with its other keys explicitly empty, so a reader never meets
    a key on one record and a KeyError on the next (the rule of ``_preflight_record``).
    """
    block: Dict[str, Any] = {
        "schema": DOOR_CHECK_SCHEMA, "state": state, "check_name": DOOR_CHECK_NAME,
        "head_sha": head_sha or "", "app_id": None, "check_run_id": None, "permit_id": None,
        "published_at": None, "read_back": None, "revoked": False,
        "revoke_outcome": REVOKE_NOT_NEEDED, "merge_outcome": MERGE_NOT_MERGED,
        "door_version": None, "integrity_sha256": None,
    }
    block.update(fields)
    return block


def _door_gate(verdict: str, message: str) -> Dict[str, Any]:
    return {"verdict": verdict, "message": message, "overridden": False, "override_reason": None}


def _door_required(target_root: Path) -> Tuple[Optional[bool], str]:
    """Whether main's ``branch_protection.yaml`` lists ``vnx-gate/door`` in ``checks[]`` (ADR-061 §4).

    The read is the branch-protection preflight's own (``_PROTECTION_READS``), not a
    second fetch. ``None`` with the reason when it is unreadable or invalid: an
    unreadable declaration is a refusal, never ``not_required``.
    """
    main_path, main_yaml = _fetch_protection_yaml(target_root, "main")
    if main_yaml.not_found:
        return False, "geen branch_protection.yaml op main"
    if main_yaml.error:
        return None, f"branch-protection-YAML op main niet leesbaar: {main_yaml.error}"
    try:
        config = parse_protection_config(main_yaml.text or "")
    except ProtectionConfigError as exc:
        return None, f"branch-protection-YAML op main ongeldig: {exc}"
    return any(check.context == DOOR_CHECK_NAME for check in config.checks), main_path


def _door_identity() -> Dict[str, Any]:
    """``door_version`` and ``integrity_sha256`` of the running door; raises when unreadable.

    The hash is sha256 over ``path NUL blob-id`` for each of ``_DOOR_INTEGRITY_PATHS``,
    with the blob id git gives those bytes (what ``_door_blob_hash_gate`` compares).
    """
    digest = hashlib.sha256()
    for path in _DOOR_INTEGRITY_PATHS:
        data = (ENGINE_ROOT / path).read_bytes()
        blob = hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()
        digest.update(f"{path}\0{blob}\n".encode("utf-8"))
    return {"door_version": read_install_version(ENGINE_ROOT), "integrity_sha256": digest.hexdigest()}


def _run_door_permit(
    args: argparse.Namespace, evaluated: list[Dict[str, Any]], head_sha: str,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """The seventh preflight: ``(gate, door_check)``, with its record appended to ``evaluated``.

    A GO is printed inside ``_merge_under_permit``'s guard, not here: from the
    publication on, even a failed print must revoke.
    """
    gate, check = _door_permit(args, evaluated, head_sha)
    try:
        gate["reason_code"] = check["state"]
        evaluated.append(_preflight_record(DOOR_GATE, gate, head_sha))
    except BaseException:
        # A permit is already standing here and `_merge_under_permit`'s guard is not entered yet.
        if check["state"] == DOOR_STATE_PERMITTED:
            _revoke_during_exception(lambda: _revoke_door_runs(
                args.pr, head_sha, check["check_run_id"], "uitzondering na het publiceren, vóór de merge",
            ))
        raise
    return gate, check


def _door_permit(
    args: argparse.Namespace, evaluated: list[Dict[str, Any]], head_sha: str,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Not required, a dry run, or a permit published and bound; anything unproven is a NO-GO.

    ``door_version`` and ``integrity_sha256`` are evidence for a permit, so they are
    established on the publication path only and stay ``None`` where nothing is published.
    """
    blank = _door_check_block(DOOR_STATE_NOT_EVALUATED, head_sha)
    required, where = _door_required(_target_root())
    if required is None:
        return _door_gate("NO-GO", f"{DOOR_CHECK_NAME}: {where}"), blank
    dry = {"revoke_outcome": REVOKE_SKIPPED_DRY_RUN} if args.dry_run else {}
    if not required:
        not_required = _door_check_block(DOOR_STATE_NOT_REQUIRED, head_sha, **dry)
        return _door_gate("GO", f"{DOOR_CHECK_NAME} niet vereist ({where}): niets gepubliceerd"), not_required
    if args.dry_run:
        return _door_gate("GO", f"dry-run: {DOOR_CHECK_NAME} vereist, niets gepubliceerd"), dict(blank, **dry)
    if not re.fullmatch(r"[0-9a-f]{40}", head_sha or ""):
        return _door_gate("NO-GO", f"{DOOR_CHECK_NAME}: geen volledige kop voor de toestemming ({head_sha!r})"), blank
    try:
        identity = _door_identity()
    except (OSError, MergeTargetError) as exc:
        return _door_gate("NO-GO", f"{DOOR_CHECK_NAME}: deur-identiteit niet vast te stellen: {exc}"), blank
    evidence = {
        "schema": forge_gate_publisher.DOOR_EVIDENCE_SCHEMA, "source": forge_gate_publisher.DOOR_EVIDENCE_SOURCE,
        "pr_number": args.pr, "head_sha": head_sha,
        # The records of the gates before the door, out of the ledger the receipt is built from (R7).
        "preflight_gates": [record for record in _preflight_ledger(evaluated) if record["gate"] != DOOR_GATE],
        # What the door read at its start, never the absence of a record: a lost record is refused as missing.
        **{f"{name}_mode": "off" for name in SWITCHED_GATES if getattr(args, f"{name}_mode", None) == "off"},
        "door_version": identity["door_version"],
        "integrity": {"paths": len(_DOOR_INTEGRITY_PATHS), "sha256": identity["integrity_sha256"]},
    }
    return _publish_and_bind(args.pr, head_sha, evidence, dict(blank, **identity))


def _publish_and_bind(
    pr: int, head_sha: str, evidence: Dict[str, Any], check: Dict[str, Any],
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Publish through D3, read back, bind ``permit_id`` to the run; revoke on any failure.

    The head's door runs are read first: a head the door cannot read (no App key,
    no network) is a NO-GO before anything is published, with nothing to revoke.
    """
    root = _target_root()
    try:
        forge_gate_publisher.door_runs_on_head(head_sha, project_root=root)
    except ForgeCheckRunError as exc:
        return _door_gate("NO-GO", f"{DOOR_CHECK_NAME}: deurruns niet leesbaar, niets gepubliceerd: {exc}"), check
    run_id: Optional[int] = None
    try:
        run_id = forge_gate_publisher.publish_door_permit(evidence, sha=head_sha, pr=pr, project_root=root)
        run, attempts = forge_gate_publisher.read_back_door_counted(head_sha, run_id, project_root=root)
        app_id = run["app"]["id"]
        permit = dict(
            check, state=DOOR_STATE_PERMITTED, app_id=app_id, check_run_id=run_id,
            permit_id=f"{app_id}:{head_sha}:{run_id}", published_at=utc_now_iso(),
            read_back={"conclusion": run["conclusion"], "id": run["id"], "readback_attempts": attempts},
        )
        go = _door_gate("GO", f"{DOOR_CHECK_NAME} gepubliceerd en teruggelezen: {permit['permit_id']}")
    except ForgeCheckRunError as exc:
        outcome = _revoke_door_runs(pr, head_sha, run_id, f"de deur weigerde: {exc}")
        refused = dict(check, check_run_id=run_id, revoked=outcome == REVOKED, revoke_outcome=outcome)
        return _door_gate("NO-GO", f"{DOOR_CHECK_NAME} niet bevestigd op {head_sha[:12]}: {exc}"), refused
    except BaseException:
        _revoke_during_exception(lambda: _revoke_door_runs(pr, head_sha, run_id, "uitzondering bij het publiceren"))
        raise
    return go, permit


def _revoke_door_runs(pr: int, head_sha: str, known_id: Optional[int], reason: str) -> str:
    """Revoke every own door run on the head that could still permit, by D3's PATCH to ``failure``.

    That is the run this call made or bound (``known_id``) plus every own run on the head
    not on ``failure``: GitHub lets ``neutral`` and ``skipped`` satisfy a required check.
    ``revoked`` only when the head was readable and every PATCH landed; otherwise
    ``revoke_failed`` with a blocker open item (ADR-061 §5). No run: ``not_needed``.
    """
    root = _target_root()
    try:
        own, unseen = forge_gate_publisher.door_runs_on_head(head_sha, project_root=root).own, ""
    except ForgeCheckRunError as exc:
        own, unseen = [], f"deurruns op de kop niet leesbaar: {exc}"
    ids = [] if known_id is None else [known_id]
    ids += [run.get("id") for run in own if run.get("conclusion") != CONCLUSION_FAILURE and run.get("id") not in ids]
    results = {run_id: _revoke_one(run_id, reason[:200], head_sha, pr, root) for run_id in ids}
    failed = [f"run {run_id}: {result}" for run_id, result in results.items() if result != REVOKED]
    if unseen or failed:
        _file_revoke_blocker(pr, head_sha, ids, "; ".join(([unseen] if unseen else []) + failed))
        return REVOKE_FAILED
    return REVOKED if ids else REVOKE_NOT_NEEDED


def _revoke_one(run_id: Any, reason: str, head_sha: str, pr: int, root: Path) -> str:
    """D3's ``revoke_door`` for one run; a refusal before its PATCH is ``revoke_failed``."""
    try:
        return forge_gate_publisher.revoke_door(run_id, reason, sha=head_sha, pr=pr, project_root=root)
    except ForgeCheckRunError as exc:
        return f"{REVOKE_FAILED} ({exc})"


def _revoke_during_exception(revoke: Callable[[], Any]) -> None:
    """Revoke while an exception is on its way out; a failure here never replaces that exception."""
    try:
        revoke()
    except Exception as exc:  # reported; the caller re-raises the exception it is handling
        print(f"FATAL: intrekking tijdens een uitzondering faalde zelf: {exc}", file=sys.stderr)


def _file_revoke_blocker(pr: int, head_sha: str, ids: List[Any], why: str) -> None:
    """A revocation that did not land: the run may still read ``success``, so a blocker open item."""
    recovery = f"python3 scripts/pr_merge.py --pr {pr}"
    details = (
        f"{DOOR_CHECK_NAME} op PR #{pr} (kop {head_sha}, runs {ids}) is niet ingetrokken en kan nog "
        f"op success staan: {why}. Herstel: {recovery}"
    )
    print(f"BLOCKER: {details}", file=sys.stderr)
    try:
        from open_items_manager import add_item_programmatic
        add_item_programmatic(
            title=f"{DOOR_CHECK_NAME}: toestemming op PR #{pr} niet ingetrokken", severity="blocker",
            dispatch_id="door-permit", details=details, dedup_key=f"door-revoke:{pr}:{head_sha}",
            source="pr_merge_door",
        )
    except Exception as exc:  # the BLOCKER line above stands and the exit is non-zero either way
        print(f"FATAL: blocker-open-item niet geschreven: {exc}", file=sys.stderr)


def _merge_outcome_after_failure(pr_number: int) -> str:
    """``not_merged`` or ``unknown`` for a merge that was not confirmed, read off GitHub's state.

    ``not_merged`` only on positive evidence that no merge is pending: ``CLOSED``, or
    ``OPEN`` with ``autoMergeRequest`` explicitly null. Unreadable, ``MERGED`` after a
    reported failure, an armed auto-merge or a missing key: ``unknown``.
    """
    try:
        result = _gh(["pr", "view", str(pr_number), "--json", "state,autoMergeRequest"])
        data = json.loads(result.stdout) if result.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, TypeError, json.JSONDecodeError):
        data = None
    if not isinstance(data, dict) or "autoMergeRequest" not in data:
        return MERGE_UNKNOWN
    if data.get("state") == "CLOSED" or (data.get("state") == "OPEN" and data["autoMergeRequest"] is None):
        return MERGE_NOT_MERGED
    return MERGE_UNKNOWN


def _revoke_after_merge(
    args: argparse.Namespace, check: Dict[str, Any], evaluated: list[Dict[str, Any]],
    head_sha: str, merge_outcome: str, reason: str, landed: Optional[List[bool]] = None,
    main_admission: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Revoke the permit after a merge that is not confirmed, and record it as ``pr_merge_refused``.

    ``landed`` gets a ``True`` the moment the revocation has completed (landed or reported
    as a blocker), so a failure in the receipt write after it never triggers a second PATCH.
    """
    outcome = _revoke_door_runs(args.pr, head_sha, check["check_run_id"], f"merge {merge_outcome}: {reason}")
    if landed is not None:
        landed.append(True)
    door_check = dict(check, merge_outcome=merge_outcome, revoked=outcome == REVOKED, revoke_outcome=outcome)
    _write_refusal_receipt(
        pr_number=args.pr, dispatch_id=args.dispatch_id or "", gate_name="merge",
        ledger=_preflight_ledger(evaluated), head_sha=head_sha, door_check=door_check,
        main_admission=main_admission,
    )
    return door_check


def _merge_under_permit(
    args: argparse.Namespace, gate: Dict[str, Any], check: Dict[str, Any],
    evaluated: list[Dict[str, Any]], head_sha: str, merge: Callable[[Callable[[], None]], Dict[str, Any]],
    main_admission: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """The merge under the permit: only a confirmed merge leaves it standing (ADR-061 §5).

    Three triggers revoke, each by D3's PATCH to ``failure``: a merge that did not
    happen, an outcome that is unknown, and any exception before a confirmed merge
    (revoked, then re-raised: this guard never swallows). Without a permit
    (``not_required``, a dry run) the merge runs as it did before the door, and a
    ``not_required`` result stays the shape it had (state A0: nothing changes for a
    project without the entry); its receipt carries ``door_check`` all the same.

    ``merge`` gets the confirmation callback and calls it the moment the merge is
    confirmed, before its bookkeeping (``merge_pr``'s ``on_merged``). From then on the
    guard is off: an exception in the receipt write, the register event or anything
    after it propagates, and never revokes or writes ``pr_merge_refused``.
    """
    permitted = check["state"] == DOOR_STATE_PERMITTED
    confirmed: List[bool] = []  # a True the moment the merge is confirmed, before any bookkeeping
    revocation_done: List[bool] = []  # filled by `_revoke_after_merge` once its revocation completed
    try:
        print(f"Door gate: {gate['message']}")
        result = merge(lambda: confirmed.append(True))
        if result.get("success") is True and not confirmed:
            confirmed.append(True)  # the same evidence from a merge that reports it only on return
        if not permitted:
            if check["state"] != DOOR_STATE_NOT_REQUIRED:  # a dry run under a required door
                result["door_check"] = check
            return result
        if confirmed:
            result["door_check"] = dict(check, merge_outcome=MERGE_MERGED)
            return result
        outcome = _merge_outcome_after_failure(args.pr)
        result["door_check"] = _revoke_after_merge(
            args, check, evaluated, head_sha, outcome, str(result.get("error") or "merge niet bevestigd"),
            landed=revocation_done, main_admission=main_admission,
        )
        return result
    except BaseException:
        # Everything from the publication to a confirmed merge or a completed revocation is in
        # here: the outcome lookup and the refusal result included. One revocation at most, and
        # none once the merge is confirmed: its pr_merged must never meet a pr_merge_refused.
        if permitted and confirmed:
            _say_permit_stands_after_merge(args.pr)
        elif permitted and not revocation_done:
            _revoke_during_exception(lambda: _revoke_after_merge(
                args, check, evaluated, head_sha, MERGE_UNKNOWN, "uitzondering vóór een bevestigde merge",
                landed=revocation_done, main_admission=main_admission,
            ))
        raise


def _say_permit_stands_after_merge(pr: int) -> None:
    """A confirmed merge whose bookkeeping raised: said on stderr; the exception stays the one that leaves.

    A broken or closed stderr (``OSError``, ``ValueError``) is suppressed so it never
    replaces the exception the guard is re-raising.
    """
    with contextlib.suppress(OSError, ValueError):
        print(
            f"FATAL: PR #{pr} is gemerged; de boekhouding daarna brak af. De toestemming blijft staan: "
            f"niets ingetrokken, geen pr_merge_refused. Het pr_merged-receipt kan ontbreken.",
            file=sys.stderr,
        )


def _read_main_admission() -> Dict[str, Any]:
    """The admission on main for the active target, as ``Admission.to_dict()``.

    Mode off (``VNX_MAIN_UNVERIFIED_MAX`` unset and the store readable) returns
    ``MAIN_ADMISSION_OFF`` WITHOUT reading the window: no ``gh`` call, so the merge
    and its API quota stay as they were. The state dir is the door's own
    (``ensure_env``); the project id is the one that state dir belongs to
    (``project_id_from_state_dir``). A state dir that names no project holds no
    ``project_config`` row for one, so the registry's env and default are the whole answer.
    """
    state_dir, project_id = active_store()
    max_n, max_age, invalid = read_admission_config(project_id, state_dir)
    if max_n is None and not invalid:
        return dict(MAIN_ADMISSION_OFF)
    window = read_window(_target_root(), state_dir=state_dir, max_age_min=max_age)
    return admit_main(window, max_unverified=max_n, max_age_min=max_age, invalid_config=invalid).to_dict()


def _run_main_gate(args: argparse.Namespace, head_sha: str) -> Dict[str, Any]:
    """The ``main`` preflight (ADR-073): may one more merge enter the window on main?

    Off without ``VNX_MAIN_UNVERIFIED_MAX``; with it a red, unmeasurable or full window is a
    NO-GO, and so is any exception while reading (fail closed, the type in the reason). Only a
    verdict that is exactly ``GO`` passes. ``--override-main`` turns a NO-GO into a GO with the
    reason on the record; an empty reason is refused, and on a GO the flag is reported unused.
    The gate carries ``admission``: the record ``main_admission`` on both receipts is built from.
    """
    try:
        admission = _read_main_admission()
    except Exception as exc:  # vnx-silent-except: any failure to read the window is a NO-GO that names the exception type
        admission = {"mode": "unknown", "verdict": "NO-GO", "max_unverified": None,
                     "reason": f"window_unreadable: {type(exc).__name__}"}
    go = admission.get("verdict") == "GO"
    gate: Dict[str, Any] = {
        "verdict": "GO" if go else "NO-GO",
        "message": f"{admission.get('mode')}: {admission.get('reason')}",
        "overridden": False, "override_reason": None, "override_unnecessary": False,
        "mode": str(admission.get("mode") or ""), "admission": admission,
    }
    override = getattr(args, "override_main", None)
    if override is None:
        return gate
    if go:
        gate.update(override_unnecessary=True, message=f"{gate['message']} — --override-main was niet nodig; geen override op de receipt")
        return gate
    reason = override.strip()
    if not reason:
        gate["message"] = "override zonder reden geweigerd: --override-main vereist een niet-lege reden (geen stille bypass)"
        gate["override_reason"] = reason
        return gate
    gate.update(verdict="GO", overridden=True, override_reason=reason, message=f"{gate['message']} — overschreven: {reason}")
    return gate


def _run_pr_size_gate(pr_number: int, pr_data: Optional[Dict[str, Any]], head_sha: str) -> Dict[str, Any]:
    """The ``pr_size`` preflight (ADR-088): ``pr_size_policy.verdict`` on the pinned head, in the target repo.

    Read with the door's own project and store (``active_store``), never GitHub's additions field; above the
    limit the operator's grant in that store's inbox ledger decides (PG-4), and goes on the record and receipt.
    A NO-GO verdict refuses; GO and WARN pass, WARN with its reason on the record and the receipt.
    Any other outcome, and any exception, is a NO-GO: an unknown result is never a pass.
    """
    import config_store_db
    import pr_size_policy

    try:
        state_dir, project_id = active_store()
        resolver = config_store_db.make_db_resolver(lambda _pid: state_dir, raise_on_error=True)
        verdict = pr_size_policy.verdict(pr_number, head_sha, (pr_data or {}).get("baseRefName"), _target_root(),
                                         project_id=project_id, resolver=resolver, state_dir=state_dir)
    except Exception as exc:  # vnx-silent-except: any failure to judge the size is a NO-GO naming the type
        verdict = pr_size_policy.Verdict("NO-GO", "pr_size_unmeasured", detail=f"door: {type(exc).__name__}: {exc}")
    block = {name: getattr(verdict, name)
             for name in PR_SIZE_FIELDS + ("reason", "waived", "detail", "errors") + pr_size_policy.GRANT_FIELDS}
    block.update(verdict=verdict.outcome, security_paths_hit=list(verdict.security_paths_hit),
                 errors=list(verdict.errors))
    passed = verdict.outcome in ("GO", "WARN")
    if verdict.waived:
        summary = f"mode off, waived: {verdict.waived}"
    elif verdict.lines is None:
        summary = f"not measured, mode {verdict.mode or '-'}"
    else:
        summary = f"{verdict.lines} lines, limit {verdict.limit} ({verdict.limit_kind}), mode {verdict.mode}"
    message = f"pr_size {verdict.outcome}: {summary}" + (f"; {verdict.reason}: {verdict.detail}" if verdict.reason else "")
    print(f"PR-size gate: {message}", file=sys.stderr if verdict.reason else sys.stdout)
    return {"verdict": "GO" if passed else "NO-GO", "message": message, "overridden": False, "override_reason": None,
            "reason_code": verdict.reason, "mode": verdict.mode, "pr_size": block}


def _run_pause_gate(args: argparse.Namespace, override_recorded: bool = False) -> Dict[str, Any]:
    """The ``morning_pause`` preflight (ADR-095): NO-GO while paused, GO with ``--override-morning-pause`` and a reason.

    Every refusal and override is a line in ``morning_round.ndjson``; a failing append is printed, never a pass.
    ``override_recorded`` (the recheck under the lock) means this merge's override line is already
    written: a paused verdict with the reason is then a GO without a second line.
    """
    import morning_pause_gate as pause

    state_dir, project_id = active_store()
    try:
        verdict = pause.morning_pause_verdict(project_id, datetime.now(timezone.utc), state_dir=state_dir)
    except Exception as exc:  # vnx-silent-except: a failure to read the pause is a NO-GO that names the type
        verdict = pause.MorningPauseVerdict(True, f"morning_pause_unreadable: {type(exc).__name__}")
    override = getattr(args, "override_morning_pause", None)
    reason = (override or "").strip()
    gate: Dict[str, Any] = {
        "verdict": "NO-GO" if verdict.paused else "GO", "message": f"morning_pause: {verdict.reason}",
        "overridden": False, "override_reason": None, "override_unnecessary": override is not None and not verdict.paused,
    }
    if not verdict.paused:
        return gate
    if override is not None and not reason:
        gate["message"] += "; override refused: --override-morning-pause needs a non-empty reason"
    if reason and override_recorded:
        gate.update(verdict="GO", overridden=True, override_reason=reason, message=f"{gate['message']}; overridden: {reason}")
        return gate
    kind = "override" if reason else "refused"
    ref = f"PR #{args.pr}" + (f" {args.dispatch_id}" if args.dispatch_id else "")
    event_error = pause.record_event(
        kind, verdict, project_id=project_id, state_dir=state_dir, surface="merge", ref=ref, reason=reason or verdict.reason)
    pause.report_event_error(event_error)
    if reason and event_error:
        # An override is only valid with its audit line: the type is the text before the first colon, or the whole text.
        error_type = event_error.split(":", 1)[0]
        gate["message"] += f"; morning_pause_override_unrecorded: {error_type}"
    elif reason:
        gate.update(verdict="GO", overridden=True, override_reason=reason, message=f"{gate['message']}; overridden: {reason}")
    return gate


def _merge_result_record(evaluated: list[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    return next((r for r in evaluated if r.get("gate") == MERGE_RESULT_GATE), None)


def _start_ledger(args: argparse.Namespace) -> list[Dict[str, Any]]:
    """Per switched gate nothing in mode off; else the record of a gate that did not look yet, with the mode of this run."""
    ledger = []
    for name, *setting in ((MERGE_RESULT_GATE,), (STABILITY_GATE, *STABILITY_MODE)):
        mode, note = read_merge_result_mode(active_store, *setting)
        setattr(args, f"{name}_mode", mode)
        ledger += [] if mode == "off" else [_preflight_record(name, {"verdict": VERDICT_NOT_EVALUATED, "mode": mode, "mode_note": note})]
    return ledger


def _run_test_preflights(args, evaluated, head_sha, refuse, pr_data) -> Optional[int]:
    """``merge_result``, then ``test_stability`` (ADR-129), which looks once: its evidence is bound to the pinned head."""
    refused = _run_merge_result_preflight(args, evaluated, head_sha, refuse, pr_data)
    before = next((r for r in evaluated if r["gate"] == STABILITY_GATE), None)
    if refused is not None or before is None:
        return refused
    gate = dict(check_stability(_target_root(), head_sha, before["mode"], getattr(args, "override_stability", None)), mode_note=before["mode_note"])
    evaluated[:] = [r for r in evaluated if r is not before] + [_preflight_record(STABILITY_GATE, gate, head_sha)]
    if gate["verdict"] != "GO":
        return refuse(STABILITY_GATE, gate, "test_stability_gate")
    print(("OVERRIDE: " if gate["overridden"] else "Test-stability gate: ") + gate["message"], file=sys.stderr if gate["reason_code"] else sys.stdout)
    return None


def _run_merge_result_preflight(args, evaluated, head_sha, refuse, pr_data) -> Optional[int]:
    """The ``merge_result`` gate (ADR-109), in its place and again under the lock: the last look is the record.

    Nothing in mode off. No flag opens it; the refusal's exit code on a NO-GO.
    """
    before = _merge_result_record(evaluated)
    if before is None:
        return None
    from merge_result_gate import PullRequest, _read_pair, read_merged_tree
    state_dir, project_id = active_store()
    gate = check_merge_result(
        _target_root(), state_dir, project_id or "", args.pr, head_sha, (pr_data or {}).get("baseRefName"), before["mode"],
        lambda root, base: _read_pair(root, lambda: PullRequest(head_sha, base, True))[1], read_merged_tree)
    gate["mode_note"] = before["mode_note"]
    evaluated[:] = [r for r in evaluated if r is not before] + [_preflight_record(MERGE_RESULT_GATE, gate, head_sha)]
    if gate["verdict"] != "GO":
        return refuse(MERGE_RESULT_GATE, gate, "merge_result_gate")
    print(f"Merge-result gate: {gate['message']}")
    return None


def _run_main_preflight(
    args: argparse.Namespace, evaluated: list[Dict[str, Any]], head_sha: str,
    refuse: Callable[..., int], main_admission: Dict[str, Any],
) -> Optional[int]:
    """Run the ``main`` gate, record it in ``evaluated`` and fill ``main_admission``; the refusal's exit code on a NO-GO.

    ``main_admission`` is the dict the door's ``refuse`` and its merge receipt read: the gate's
    ``admission`` plus ``overridden`` and ``override_reason``.
    """
    gate = _run_main_gate(args, head_sha)
    evaluated.append(_preflight_record(MAIN_GATE, gate, head_sha))
    main_admission.update(gate["admission"], overridden=gate["overridden"], override_reason=gate["override_reason"])
    if gate["verdict"] != "GO":
        return refuse(MAIN_GATE, gate, "main_gate")
    print(("OVERRIDE: " if gate["overridden"] else "Main gate: ") + gate["message"])
    return None


#: The lock of the ``main`` window (ADR-073, part c): one per project, in the door's own state dir.
MAIN_LOCK_FILE = "main_admission.lock"
MAIN_LOCK_TIMEOUT_S = 600.0  # the length of one merge with its checks
MAIN_LOCK_POLL_S = 0.5


class MainLockTimeout(Exception):
    """The lock stayed with another holder past ``MAIN_LOCK_TIMEOUT_S``; the message names it."""


def _lock_holder_line(fh: Any) -> str:
    fh.seek(0)
    return fh.read().strip() or "onbekende houder"


@contextlib.contextmanager
def _main_admission_lock(args: argparse.Namespace, enabled: bool) -> Any:
    """Hold the exclusive per-project lock around the re-read and the merge; yields the seconds waited.

    Disabled (mode off) it opens nothing and yields 0. Waiting polls ``LOCK_NB`` up to
    ``MAIN_LOCK_TIMEOUT_S``; a timeout raises ``MainLockTimeout`` with the holder line. The
    lock is released in ``finally``, after the receipt the caller wrote inside the block.
    """
    if not enabled:
        yield 0.0
        return
    path = Path(ensure_env()["VNX_STATE_DIR"]) / MAIN_LOCK_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    with open(path, "a+", encoding="utf-8") as fh:
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() - started >= MAIN_LOCK_TIMEOUT_S:
                    raise MainLockTimeout(f"main_lock_timeout: houder {_lock_holder_line(fh)}") from None
                time.sleep(MAIN_LOCK_POLL_S)
        try:
            fh.seek(0)
            fh.truncate()
            fh.write(f"pid={os.getpid()} pr={args.pr} since={time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\n")
            fh.flush()
            yield time.monotonic() - started
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _reread_main_gate(
    args: argparse.Namespace, evaluated: list[Dict[str, Any]], head_sha: str,
    refuse: Callable[..., int], main_admission: Dict[str, Any],
) -> Optional[int]:
    """The ``main`` gate again, under the lock: the last word before the merge. A NO-GO is a refusal."""
    gate = _run_main_gate(args, head_sha)
    admission = dict(gate["admission"])
    if gate["verdict"] != "GO":
        admission["reason"] = f"main_window_changed_under_lock: {admission.get('reason')}"
        gate["message"] = f"main_window_changed_under_lock: {gate['message']}"
    main_admission.update(admission, overridden=gate["overridden"], override_reason=gate["override_reason"])
    evaluated[:] = [r for r in evaluated if r.get("gate") != MAIN_GATE]
    evaluated.append(_preflight_record(MAIN_GATE, gate, head_sha))
    if gate["verdict"] != "GO":
        return refuse(MAIN_GATE, gate, "main_gate")
    return None


def _reread_pause_gate(
    args: argparse.Namespace, evaluated: list[Dict[str, Any]], head_sha: str, refuse: Callable[..., int],
) -> Optional[int]:
    """The ``morning_pause`` gate again after the lock wait, before the permit: the clock may have entered the pause.

    Its record replaces the first one, like the ``main`` recheck; an override the first check
    already wrote to the ledger is not written again. A NO-GO is a refusal.
    """
    first = next((r for r in evaluated if r.get("gate") == PAUSE_GATE), {})
    gate = _run_pause_gate(args, override_recorded=first.get("overridden") is True)
    evaluated[:] = [r for r in evaluated if r.get("gate") != PAUSE_GATE]
    evaluated.append(_preflight_record(PAUSE_GATE, gate, head_sha))
    if gate["verdict"] != "GO":
        return refuse(PAUSE_GATE, gate, "morning_pause_gate")
    return None


def _locked_door_merge(
    args: argparse.Namespace, evaluated: list[Dict[str, Any]], head_sha: str,
    refuse: Callable[..., int], main_admission: Dict[str, Any], finish: Callable[[], int],
) -> int:
    """Run ``finish`` (door permit, merge, receipt) under the main lock when the window or ``merge_result`` is on.

    Both off takes no lock and reads nothing again; ``merge_result`` alone takes none for a dry run. Any
    other mode, an unknown one included, locks: the window is re-read under the lock and a
    NO-GO there refuses before the permit is published. The morning pause is rechecked in
    every mode, right before the permit.
    """
    window = main_admission.get("mode") != MAIN_ADMISSION_OFF["mode"]
    locked = window or (_merge_result_record(evaluated) is not None and not args.dry_run)
    main_admission["lock_wait_s"] = 0
    try:
        with _main_admission_lock(args, locked) as waited:
            if locked:
                main_admission["lock_wait_s"] = round(waited, 3)
            if window:
                refused = _reread_main_gate(args, evaluated, head_sha, refuse, main_admission)
                if refused is not None:
                    return refused
            refused = _reread_pause_gate(args, evaluated, head_sha, refuse)
            if refused is not None:
                return refused
            return finish()
    except MainLockTimeout as exc:
        main_admission.update(mode="on" if window else "off", verdict="NO-GO", reason=str(exc), overridden=False, override_reason=None)
        gate = {"verdict": "NO-GO", "message": str(exc)}
        evaluated[:] = [r for r in evaluated if r.get("gate") != MAIN_GATE]
        evaluated.append(_preflight_record(MAIN_GATE, gate, head_sha))
        return refuse(MAIN_GATE, gate, "main_gate")


def _run_door(args: argparse.Namespace) -> int:
    """The eleven preflights, then the merge, against the active target."""
    method = args.merge_method or "squash"

    # Golf Bx, D3: every preflight's own verdict, appended as it is decided.
    # The door still returns on the FIRST NO-GO — this list is what the gates
    # after that one are recorded as `not_evaluated` from, never a reason to
    # keep running them.
    evaluated = _start_ledger(args)

    # ── Merge gate: VNX CI conclusion=success for the exact PR head ──────
    gate, pr_data = _run_optional_ci_gate(args.pr, override_reason=args.override_reason)
    gate = _apply_pinned_head(args, _apply_dispatch_base_ref(args, gate, pr_data), (pr_data or {}).get("headRefOid"))
    # The head SHA the gates approve is established once, here: the merge is
    # pinned to it (--match-head-commit) and every preflight record names it.
    head_sha = (pr_data or {}).get("headRefOid") or ""
    evaluated.append(_preflight_record("ci", gate, head_sha))

    main_admission: Dict[str, Any] = {}
    refuse = _door_refuser(args, evaluated, head_sha, main_admission)

    if gate["verdict"] != "GO":
        return refuse("ci", gate, "ci_gate")
    if gate.get("overridden"):
        print(f"OVERRIDE: {gate['message']}")
    else:
        print(f"CI gate: {gate['message']}")

    size_gate = _run_pr_size_gate(args.pr, pr_data, head_sha)
    evaluated.append(_preflight_record(PR_SIZE_GATE, size_gate, head_sha))
    if size_gate["verdict"] != "GO":
        return refuse(PR_SIZE_GATE, size_gate, "pr_size_gate")

    # ── Review gate: a passing, evidenced review-gate result must exist ────
    review_gate, _ = _run_review_gate(args.pr, override_reason=args.override_reason, dry_run=args.dry_run, **_b3_override_kwargs(args))
    evaluated.append(_preflight_record("review", review_gate, head_sha))
    if review_gate["verdict"] != "GO":
        return refuse("review", review_gate, "review_gate")
    print(("OVERRIDE: " if review_gate.get("overridden") else "Review gate: ") + review_gate["message"])

    untested = _run_test_preflights(args, evaluated, head_sha, refuse, pr_data)
    if untested is not None:
        return untested

    # ── ADR-number preflight: an added ADR file must not collide with a ────
    # number already on main (Golf B, B6). No override — always a refusal.
    adr_gate = _run_adr_gate(args.pr, pr_data=pr_data)
    evaluated.append(_preflight_record("adr", adr_gate, head_sha))
    if adr_gate["verdict"] != "GO":
        return refuse("adr", adr_gate, "adr_gate")
    print(f"ADR gate: {adr_gate['message']}")

    # ── contract_invalid gate: the latest OUTCOME receipt for the dispatch ──
    # must not be contract_invalid (Golf B, B7). A missing --dispatch-id is
    # resolved from the PR number first, so omitting the flag is not a bypass.
    contract_gate = _run_contract_invalid_gate(
        args.dispatch_id,
        pr_number=args.pr,
        override_reason=args.override_contract_invalid,
    )
    evaluated.append(_preflight_record("contract_invalid", contract_gate, head_sha))
    if contract_gate["verdict"] != "GO":
        return refuse("contract_invalid", contract_gate, "contract_invalid_gate")
    if contract_gate.get("overridden"):
        print(f"OVERRIDE: {contract_gate['message']}")
    else:
        print(f"contract_invalid gate: {contract_gate['message']}")

    # ── Branch-protection preflight (Golf B, B1): main's live protection ───
    # must match scripts/forge/branch_protection.yaml, and this PR must not
    # weaken that YAML relative to main. Only --allow-weaken overrides a
    # weakening; drift between live and main's own YAML has no override.
    protection_gate = _run_branch_protection_gate(
        args.pr, pr_data=pr_data, allow_weaken_reason=args.allow_weaken)
    evaluated.append(_protection_record(protection_gate, head_sha, evaluated))
    if protection_gate["verdict"] != "GO":
        return refuse("branch_protection", protection_gate, "branch_protection_gate")
    if protection_gate.get("overridden"):
        print(f"OVERRIDE: {protection_gate['message']}")
    else:
        print(f"Branch-protection gate: {protection_gate['message']}")
    # A warn GO merged past something: say so where a person reading only the
    # error stream still sees it. The same text is in the preflight record.
    for warning in protection_gate.get("warnings") or []:
        print(f"WARN: {warning}", file=sys.stderr)

    # ── Main-window preflight (ADR-073): off without VNX_MAIN_UNVERIFIED_MAX ──
    main_exit = _run_main_preflight(args, evaluated, head_sha, refuse, main_admission)
    if main_exit is not None:
        return main_exit

    pause_gate = _run_pause_gate(args)
    evaluated.append(_preflight_record(PAUSE_GATE, pause_gate, head_sha))
    if pause_gate["verdict"] != "GO":
        return refuse(PAUSE_GATE, pause_gate, "morning_pause_gate")
    print(("OVERRIDE: " if pause_gate["overridden"] else "Morning-pause gate: ") + pause_gate["message"])

    contract_invalid_override = {"flag": "--override-contract-invalid", "reason": contract_gate["override_reason"]} if contract_gate.get("overridden") else None

    # ── Shadow seat rule (track tweede-stoel-op-signaal, PR 2) ─────────────
    # Gathered in one helper and handed to merge_pr, which records it in its
    # result: nothing in this door reads it, and a failure while gathering
    # lands as UNKNOWN fields inside it.
    shadow_seat_rule = _door_shadow_seat_rule(args, head_sha, pr_data, review_gate)

    # ── Door preflight and merge, under the main lock when the window is on ──
    # The lock is taken after the early read and released only after the receipt; the
    # window is read again under it right before the permit and the merge (ADR-073).
    def finish() -> int:
        return _door_permit_and_merge(args, evaluated, head_sha, refuse, main_admission, dict(
            method=method, pr_data=pr_data, review_gate=review_gate, shadow_seat_rule=shadow_seat_rule,
            contract_invalid_override=contract_invalid_override))

    return _locked_door_merge(args, evaluated, head_sha, refuse, main_admission, finish)


def _door_permit_and_merge(
    args: argparse.Namespace, evaluated: list[Dict[str, Any]], head_sha: str,
    refuse: Callable[..., int], main_admission: Dict[str, Any], ctx: Dict[str, Any],
) -> int:
    """The door preflight (the last one), the merge under its permit, and the CLI report."""
    review_gate, pr_data, method = ctx["review_gate"], ctx["pr_data"], ctx["method"]
    untested = _run_merge_result_preflight(args, evaluated, head_sha, refuse, pr_data)  # main can move during the wait
    if untested is not None:
        return untested
    # ── Door preflight (deur D4, ADR-061 §3-§5): the last one ──────────────
    # Published right before the merge, and only when main requires it. From
    # here on only a confirmed merge leaves the permit standing.
    door_gate, door_check = _run_door_permit(args, evaluated, head_sha)
    if door_gate["verdict"] != "GO":
        return refuse("door", door_gate, "door_gate", door_check)

    # All of them ran and approved: the ledger pads nothing here.
    result = _merge_under_permit(args, door_gate, door_check, evaluated, head_sha, main_admission=main_admission, merge=lambda on_merged: merge_pr(
        pr_number=args.pr, dispatch_id=args.dispatch_id or "", merge_method=method,
        dry_run=args.dry_run, head_sha=head_sha, pr_data=pr_data,
        contract_invalid_override=ctx["contract_invalid_override"],
        preflight_gates=_preflight_ledger(evaluated), door_check=door_check, main_admission=main_admission,
        review_seats=review_gate.get("review_seats"),
        shadow_seat_rule=ctx["shadow_seat_rule"], on_merged=on_merged,
    ))
    result["target_repo"] = _ACTIVE_TARGET.repo if _ACTIVE_TARGET is not None else ""
    return _report_merge(args, result, method)


def _report_merge(args: argparse.Namespace, result: Dict[str, Any], method: str) -> int:
    """Print the merge outcome and return the CLI's exit code.

    ``success`` and ``receipt_ok`` count only as ``True`` itself, the rule the door's
    guard reads ``success`` by: a missing or non-bool value is a merge not confirmed.
    """
    merged = result.get("success") is True
    proven = merged and result.get("receipt_ok") is True
    if args.json:
        print(json.dumps(result, indent=2))
    elif args.dry_run:
        # dry-run: no merge, no receipt, exit 0 (unchanged behavior).
        print(f"OK: PR #{args.pr} (dry-run) via {method}")
    elif proven:
        # merge gebeurd + receipt geland -> exit 0
        print(f"OK: PR #{args.pr} merged via {method}")
        if result.get("receipt_status"):
            print(f"    receipt: {result['receipt_status']}")
        print(f"    register: {'ok' if result['register_ok'] else 'warn-not-written'}")
    elif merged:
        # merge gebeurd + receipt NIET geland -> non-zero, tekst maakt
        # onmiskenbaar duidelijk dat de merge wél is doorgegaan en alleen
        # het bewijs ontbreekt (OI-1518). De FATAL-regel is al op stderr
        # gezet in merge_pr(); hier de korte samenvatting op stdout.
        print(
            f"ERROR: PR #{args.pr} WAS MERGED but the receipt did not land "
            f"(status={result.get('receipt_status')!r}). The merge is irreversible; "
            f"only the audit-trail proof is missing. See stderr.",
            file=sys.stderr,
        )
    else:
        # merge niet gebeurd -> non-zero, bestaande tekst
        print(f"ERROR: {result.get('error') or 'merge niet bevestigd'}", file=sys.stderr)

    # CLI verdict (OI-1518): exit 0 only on dry-run, or on a merge whose
    # binding receipt actually landed. A merge without proof is non-zero.
    if args.dry_run:
        return EXIT_OK
    if proven:
        return EXIT_OK
    return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
