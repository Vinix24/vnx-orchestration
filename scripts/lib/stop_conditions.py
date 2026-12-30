"""stop_conditions.py — measurable stop-conditions for an autonomous T0 chain.

The T0 orchestrator role (``.claude/terminals/T0/role-orchestrator.md``,
section "Stop conditions (wake operator)") names six cases where an
autonomous chain must halt and wake the operator (E1-E6). Until this module,
that list existed only as prose: nothing in the fabric measured any of them,
so a chain running unattended had no way to observe its own stop conditions.

This module measures FOUR of the six:

  1. ``check_main_ci_red``              — E1 (main branch CI conclusion != success)
  2. ``check_gh_auth_dead``              — E4 (gh cannot authenticate, or quota is 0)
  3. ``check_provider_exhausted``        — a provider refuses structurally (the
     live example: kimi has returned HTTP 403 access_terminated_error on its
     weekly quota since 2026-09-03 — failure_class "auth_rejected" on the
     receipt ledger)
  4. ``check_repeated_gate_failure_cause`` — E6 (N consecutive PR gate results
     blocked by the same recurring cause)

E2 (data-loss risk) and E3 (secrets in logs/PRs) are NOT measured here: both
require judging the CONTENT of a diff or a log line, not a state signal this
module can read cheaply and deterministically. Building a shallow pattern
match for either would produce exactly the false confidence this dispatch
exists to avoid — a check that looks like it covers E2/E3 but doesn't. They
stay prose-only pending a dedicated design.

Data model — a THIRD branch, not a third value of an existing branch
----------------------------------------------------------------------
Every check answers one of three things, never two:

  - ``CheckStatus.TRIGGERED``    — the condition holds; halt.
  - ``CheckStatus.CLEAR``        — measured, and the condition does not hold.
  - ``CheckStatus.UNMEASURABLE`` — could not be measured (tool missing, file
    absent, not enough data, a timeout, unparseable output, ...).

``UNMEASURABLE`` never collapses into ``CLEAR`` ("no evidence of harm" is not
"evidence of no harm") and never collapses into ``TRIGGERED`` (a halt must be
backed by a real reading, not a shrug). A caller that only checks
``status == CheckStatus.TRIGGERED`` before proceeding is correct by
construction: unmeasurable is silently *not* a green light.

Wiring note (deliberately out of scope here)
---------------------------------------------
This module is self-contained and callable/testable on its own. Calling it
from the dispatch door (``dispatch_cli.py``) is a separate, later PR — see
the module's own dispatch note. Do not import this module from
``dispatch_cli.py`` in the same change that adds it.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Optional, Sequence, Set, Tuple

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import main_window  # noqa: E402
from project_root import resolve_project_root  # noqa: E402
from event_outcome_semantics import COMPLETION_EVENT_TYPES  # noqa: E402
from identity_block import UNKNOWN  # noqa: E402
from ledger_end_line import DISPATCH_FINISHED_EVENT_TYPE, end_status  # noqa: E402
from receipt_verdict import HARD_FAILURE_STATUSES, SUCCESS_STATUSES  # noqa: E402
# Load-bearing, unlike the advisory FAILURE_CLASSES cross-check below: this is
# the exact reason-string gate_recorder books a quota refusal under, and E6
# excludes it from the streak. A local copy of the literal here would be a
# second vocabulary that drifts silently the moment the writer's changes.
# failure_classification is stdlib-only and a sibling in this same directory,
# so importing it keeps this module's standalone-importable contract intact —
# importing gate_recorder (which pulls the whole receipt stack) would not.
from failure_classification import GATE_QUOTA_REFUSAL_REASON as QUOTA_REFUSAL_REASON  # noqa: E402
from failure_classification import GATE_EMPTY_PR_DIFF_REASON, GATE_GITHUB_RATE_LIMITED_REASON, GATE_MODEL_AT_CAPACITY_REASON  # noqa: E402
# The prefix of the one synthetic blocking entry gate_artifacts adds to a
# rejection with no blocking finding (OI-1938). Imported, never copied: the
# literal lives in failure_classification, and gate_artifacts imports it from
# there too. Importing it from gate_artifacts would pull gate_recorder and yaml
# and break this module's standalone-importable contract.
from failure_classification import VERDICT_ENTRY_PREFIX  # noqa: E402
from failure_classification import VERDICT_WITHOUT_FINDINGS  # noqa: E402

try:
    from failure_classification import FAILURE_CLASSES as _KNOWN_FAILURE_CLASSES
except ImportError:  # vnx-silent-except: cross-check is advisory only, module must stay importable standalone
    _KNOWN_FAILURE_CLASSES = None


# ── Data model ──────────────────────────────────────────────────────────────


class CheckStatus(str, Enum):
    TRIGGERED = "triggered"
    CLEAR = "clear"
    UNMEASURABLE = "unmeasurable"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass
class StopConditionResult:
    check_id: str
    status: CheckStatus
    message: str
    evidence: Dict[str, Any] = field(default_factory=dict)
    checked_at: str = field(default_factory=_utc_now_iso)

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["status"] = self.status.value
        return d


def _triggered(check_id: str, message: str, **evidence: Any) -> StopConditionResult:
    return StopConditionResult(check_id, CheckStatus.TRIGGERED, message, evidence=evidence)


def _clear(check_id: str, message: str, **evidence: Any) -> StopConditionResult:
    return StopConditionResult(check_id, CheckStatus.CLEAR, message, evidence=evidence)


def _unmeasurable(check_id: str, message: str, **evidence: Any) -> StopConditionResult:
    return StopConditionResult(check_id, CheckStatus.UNMEASURABLE, message, evidence=evidence)


def _combine(check_id: str, sub_results: List[StopConditionResult], *, sub_key: str) -> StopConditionResult:
    """Fold N per-entity sub-results (per-provider, per-gate, ...) into one.

    ANY triggered sub-result -> TRIGGERED overall (fail loud on a single hit).
    Else, if AT LEAST ONE sub-result was actually measured (CLEAR) -> CLEAR.
    Else (every sub-result is UNMEASURABLE, or there were none) -> UNMEASURABLE.
    """
    by_id = {r.check_id: r.to_dict() for r in sub_results}
    triggered = [r for r in sub_results if r.status == CheckStatus.TRIGGERED]
    if triggered:
        return _triggered(
            check_id,
            "; ".join(r.message for r in triggered),
            **{sub_key: by_id},
        )
    if any(r.status == CheckStatus.CLEAR for r in sub_results):
        return _clear(
            check_id,
            f"{len(sub_results)} sub-check(s) gemeten, geen triggered",
            **{sub_key: by_id},
        )
    return _unmeasurable(
        check_id,
        "geen van de sub-checks kon gemeten worden" if sub_results else "geen meetbare entiteiten gevonden",
        **{sub_key: by_id},
    )


def _parse_iso(value: Any) -> Optional[datetime]:
    """Parse an ISO-8601 timestamp; None on anything not cleanly parseable.

    Mirrors merge_preflight_ci_check._parse_created_at: a missing/unparseable
    timestamp means "order unknown" to the caller, never "sorts first" or
    "sorts last" (OI-1613 precedent) — so this returns None rather than
    raising or guessing.
    """
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


# ── Path resolution (mirrors dispatch_register.py's fallback chain) ────────


class StateDirUnresolvable(RuntimeError):
    """Raised when VNX_STATE_DIR cannot be resolved by any legitimate means.

    There is deliberately NO further fallback beyond the canonical resolver
    and the direct env-var overrides: a ``resolve_project_root(__file__) /
    ".vnx-data" / "state"`` last resort is exactly the bug class the
    central-mode path gate (``scripts/check_no_file_derived_data_paths.py``)
    exists to block — in a central install that derivation resolves the
    shared fabric checkout's own ``.vnx-data``, not the project's
    ``~/.vnx-data/<project_id>``, forking state and producing split-brain.
    A caller that cannot resolve the canonical state dir must read that as
    "this measurement is UNMEASURABLE", never synthesize a wrong path.
    """


def _resolve_state_dir() -> Path:
    """Resolve VNX_STATE_DIR via the canonical resolver, or the same direct
    env-var overrides dispatch_register.py honors when it is unavailable.

    Raises StateDirUnresolvable when neither works. Callers that need a
    default state dir must catch this and report UNMEASURABLE — see the
    module docstring's tri-state contract.
    """
    try:
        from vnx_paths import resolve_paths

        return Path(resolve_paths()["VNX_STATE_DIR"])
    except Exception:  # vnx-silent-except: fall through to the direct env-var overrides below
        pass

    state_dir_env = os.environ.get("VNX_STATE_DIR")
    if state_dir_env:
        return Path(state_dir_env)
    if os.environ.get("VNX_DATA_DIR_EXPLICIT") == "1" and os.environ.get("VNX_DATA_DIR"):
        return Path(os.environ["VNX_DATA_DIR"]) / "state"

    raise StateDirUnresolvable(
        "vnx_paths.resolve_paths() faalde en geen VNX_STATE_DIR/VNX_DATA_DIR "
        "override staat: geen repo-lokale __file__-fallback (central-mode "
        "path gate verbiedt dat expliciet, zie OI 'un-grandfathered violation')"
    )


def _default_project_root() -> Optional[Path]:
    """Best-effort project root for check_main_ci_red's ``gh`` invocation.

    Deliberately calls resolve_project_root() WITHOUT a __file__ anchor: with
    no caller_file, resolution is CWD-first (git rev-parse from the process's
    working directory), never derived from where this module physically
    lives on disk. That is exactly what a ``gh run list`` needs — the git
    checkout the orchestrator is actually running in — and it is immune to
    the central-mode keystone bug an anchored resolve_project_root(__file__)
    would reintroduce (in a central install that resolves the shared fabric
    checkout, not the project).
    """
    try:
        return resolve_project_root()
    except RuntimeError:
        return None


# ── Subprocess helper (mirrors merge_preflight_ci_check._capture) ──────────


def _capture(
    argv: List[str], *, timeout: int, cwd: Optional[str] = None
) -> Tuple[Optional[subprocess.CompletedProcess], Optional[str]]:
    """Run a command, returning (result, error_tag).

    error_tag is "missing" (binary not found), "timeout", or None. A non-zero
    exit is NOT an error_tag — the caller inspects returncode itself so it can
    distinguish "ran and said no" from "could not run at all"."""
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, cwd=cwd)
        return result, None
    except FileNotFoundError:
        return None, "missing"
    except subprocess.TimeoutExpired:
        return None, "timeout"


# ── Check 1: E1 — main-branch CI conclusion ─────────────────────────────────

DEFAULT_MAIN_BRANCH = main_window.DEFAULT_MAIN_BRANCH


def _red_window_message(window: "main_window.MainWindow", workflow: str, branch: str) -> str:
    red = window.first_red
    origin = (
        f"PR #{red.pr_number}, dispatch {red.dispatch_id}"
        if red.mapping == main_window.MAPPING_RECEIPT
        else "no_receipt"
    )
    return (
        f"{workflow} rood in het venster op '{branch}' (E1: main branch broken after merge). "
        f"Vermoedelijke oorzaak, niet bewezen: {red.sha} run {red.run_id} ({origin}); "
        f"het venster telt {len(window.entries)} merge(s) sinds de groene basis {window.base_sha}"
    )


def check_main_ci_red(
    project_root: Optional[Path] = None,
    *,
    branch: str = DEFAULT_MAIN_BRANCH,
    workflow_name: Optional[str] = None,
    gh_bin: str = "gh",
    state_dir: Optional[Path] = None,
    now: Optional[datetime] = None,
) -> StopConditionResult:
    """E1: main branch broken after merge.

    Reads the window on ``branch`` (the merges since the last green VNX CI
    run, see ``main_window``). A red run anywhere in the window is TRIGGERED, and
    so is a named NO-GO entry (``stale_run``, ``no_run``, a cancelled or timed-out
    run, an unknown conclusion), with its reason. A window with a run that is
    still running is UNMEASURABLE ("not yet known"), as is anything the reader
    could not measure.
    """
    check_id = "main_ci_red"
    resolved_workflow = main_window.resolve_ci_workflow_name(workflow_name)
    root = Path(project_root) if project_root is not None else _default_project_root()
    if root is None:
        return _unmeasurable(check_id, "kon project-root niet resolven: main-CI-status niet meetbaar")

    if shutil.which(gh_bin) is None:
        return _unmeasurable(check_id, "gh CLI niet beschikbaar: main-CI-status niet meetbaar", workflow=resolved_workflow)

    window = main_window.read_window(
        root, state_dir=state_dir, branch=branch, workflow_name=resolved_workflow, gh_bin=gh_bin, now=now
    )
    evidence = dict(workflow=resolved_workflow, branch=branch, window=window.to_dict())
    if window.verdict == main_window.VERDICT_RED:
        return _triggered(check_id, _red_window_message(window, resolved_workflow, branch), **evidence)
    if window.verdict == main_window.VERDICT_NOGO:
        nogo = window.first_nogo
        return _triggered(
            check_id,
            f"{resolved_workflow} op '{branch}': {nogo.reason} voor {nogo.sha} (run {nogo.run_id}); "
            f"het venster telt {len(window.entries)} merge(s) sinds de groene basis {window.base_sha}",
            **evidence,
        )
    if window.verdict == main_window.VERDICT_RUNNING:
        return _unmeasurable(
            check_id,
            f"{resolved_workflow} draait nog voor een merge in het venster op '{branch}': conclusie nog niet bekend",
            **evidence,
        )
    if window.verdict == main_window.VERDICT_GREEN:
        return _clear(check_id, f"{resolved_workflow} geslaagd op '{branch}': het venster is leeg", **evidence)
    return _unmeasurable(
        check_id,
        f"main-CI-venster niet meetbaar voor workflow '{resolved_workflow}' op '{branch}': {window.reason}",
        **evidence,
    )


# ── Check 2: E4 — gh auth / quota ───────────────────────────────────────────

GH_AUTH_TIMEOUT = 10
GH_RATE_LIMIT_TIMEOUT = 10


def check_morning_pause(
    state_dir: Optional[Path] = None, *, now: Optional[datetime] = None,
    get: Optional[Any] = None,
) -> StopConditionResult:
    """ADR-095: TRIGGERED while the morning pause holds, CLEAR otherwise (off by default, then nothing else is read)."""
    import morning_pause_gate as gate
    from vnx_paths import project_id_from_state_dir

    project_id = (project_id_from_state_dir(state_dir) or None) if state_dir is not None else None
    verdict = gate.morning_pause_verdict(
        project_id, now or datetime.now(timezone.utc), state_dir=state_dir, get=get)
    evidence = {"reason": verdict.reason, "day": verdict.day, "project_id": project_id}
    if verdict.paused:
        return _triggered("morning_pause", f"morning round: pause active ({verdict.reason})", **evidence)
    return _clear("morning_pause", f"morning round: no pause ({verdict.reason})", **evidence)


def check_gh_auth_dead(*, gh_bin: str = "gh") -> StopConditionResult:
    """E4: GitHub auth/quota fully dead (cannot proceed).

    Two sub-signals fold into one TRIGGERED: ``gh auth status`` failing
    outright, or the REST rate limit reading zero remaining. A missing gh
    binary or a subprocess timeout is UNMEASURABLE, not TRIGGERED — those are
    "the tool to check is unavailable", a different fact than "checked, and
    it is dead".
    """
    check_id = "gh_auth_dead"
    if shutil.which(gh_bin) is None:
        return _unmeasurable(check_id, "gh CLI niet geinstalleerd: auth-status niet meetbaar")

    auth, err = _capture([gh_bin, "auth", "status"], timeout=GH_AUTH_TIMEOUT)
    if err == "missing":
        return _unmeasurable(check_id, "gh CLI niet geinstalleerd: auth-status niet meetbaar")
    if err == "timeout":
        return _unmeasurable(check_id, "gh auth status liep vast (timeout): niet meetbaar")
    if auth is None:
        return _unmeasurable(check_id, "gh auth status gaf geen resultaat: niet meetbaar")
    if auth.returncode != 0:
        stderr = (auth.stderr or "").strip()
        return _triggered(
            check_id,
            f"gh is niet geauthenticeerd (E4: GitHub auth/quota fully dead)" + (f": {stderr[:200]}" if stderr else ""),
            stderr=stderr,
        )

    rate, err2 = _capture([gh_bin, "api", "rate_limit", "--jq", ".rate.remaining"], timeout=GH_RATE_LIMIT_TIMEOUT)
    if err2 == "missing":
        return _unmeasurable(check_id, "gh CLI verdween tussen auth-check en quota-check: niet meetbaar", auth_ok=True)
    if err2 == "timeout":
        return _unmeasurable(check_id, "gh api rate_limit liep vast (timeout): auth is OK, quotum onbekend", auth_ok=True)
    if rate is None or rate.returncode != 0:
        stderr = (rate.stderr if rate else "").strip()
        return _unmeasurable(
            check_id,
            "gh api rate_limit faalde: auth is OK, quotum onbekend" + (f" ({stderr[:200]})" if stderr else ""),
            auth_ok=True,
        )

    raw = (rate.stdout or "").strip()
    try:
        remaining = int(raw)
    except ValueError:
        return _unmeasurable(check_id, f"quota-uitvoer niet te parsen ('{raw}'): auth is OK, quotum onbekend", auth_ok=True, raw=raw)

    if remaining <= 0:
        return _triggered(check_id, f"GitHub API-quotum op (remaining={remaining}) (E4: GitHub auth/quota fully dead)", remaining=remaining)

    return _clear(check_id, f"gh geauthenticeerd, quotum remaining={remaining}", remaining=remaining)


# ── Shared receipt-ledger reading helpers ───────────────────────────────────

# ADR-045 §2: dispatch_finished is an attempt's end line, read next to the
# legacy completion family (COMPLETION_EVENT_TYPES) and the task_failed lane
# line. A start or report line is not an attempt.
_ATTEMPT_EVENT_TYPES = COMPLETION_EVENT_TYPES | {"task_failed"}

# Completion-outcome vocabulary: imported from receipt_verdict.py (ADR-035
# §3.1), the same source deliberation_panel.py and dispatch_outcome_classifier.py
# already import from — not re-typed here. HARD_FAILURE_STATUSES is WIDER
# than a hand-picked {"failed", "failure"} would be: it also carries "error",
# "blocked", "timeout", "contract_invalid". That widening is a deliberate
# improvement, not just import hygiene — see check_provider_exhausted's
# docstring for the behavior it changes and why that is more correct, not
# less. No narrower derived subset is needed: every extra status the
# canonical set adds is itself a distinguishable, non-ambiguous outcome (a
# receipt genuinely means it), so nothing here needs to strip entries back
# out.

# The two failure_classification.py classes that mean "the provider itself
# structurally refuses" — auth/quota rejection (401/403) or balance/credit
# exhaustion — as opposed to a transient model_error, timeout, or an
# unrelated unknown failure. Grounded on the live ledger 2026-09-04: kimi's
# weekly-quota 403 ("access_terminated_error") classifies as auth_rejected.
EXHAUSTION_FAILURE_CLASSES = frozenset({"auth_rejected", "credit_exhausted"})

if _KNOWN_FAILURE_CLASSES is not None:
    assert EXHAUSTION_FAILURE_CLASSES <= _KNOWN_FAILURE_CLASSES, (
        "EXHAUSTION_FAILURE_CLASSES drifted from failure_classification.FAILURE_CLASSES"
    )


def _tail_lines(path: Path, max_lines: int) -> List[str]:
    """Return up to the last ``max_lines`` non-empty lines of ``path``,
    oldest first. Streams the file line-by-line into a bounded deque —
    O(max_lines) memory regardless of file size (t0_receipts.ndjson measured
    170MB+ on 2026-09-04): a plain read_text()/readlines() would load the
    whole ledger just to look at its tail."""
    dq: deque = deque(maxlen=max_lines)
    with path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if line:
                dq.append(line)
    return list(dq)


# ── Check 3: provider/lane exhaustion ───────────────────────────────────────

DEFAULT_RECEIPT_TAIL_LINES = 5000
DEFAULT_EXHAUSTION_THRESHOLD = 3

# OI-1800: the dispatch-id prefixes of the panel lane (deliberation panel,
# plan-gate seats, plan-gate tiebreak). A receipt carries no explicit lane-of-
# origin field: ``lane`` is the transport (claude_headless, absent on provider
# lines) and ``role`` is not exclusive (plan-reviewer also rides on kimi-gate-,
# glm-gate- and test-govern- ids, measured 2026-11-14), so the id prefix is
# the only label. Minted at:
#   panel-          scripts/lib/deliberation_panel.py:510 (diverge), :702/:725/:748
#                   (contrarian/verify/synth); scripts/lib/panel_leg_cost.py:65/:70
#   plan-gate-      scripts/lib/plan_gate_panel.py:2354
#   plan-tiebreak-  scripts/lib/plan_gate_tiebreaker.py:1107; scripts/planning_cli.py:4606
PANEL_LANE_DISPATCH_PREFIXES: Tuple[str, ...] = ("panel-", "plan-gate-", "plan-tiebreak-")


def is_panel_lane_dispatch(dispatch_id: Any) -> bool:
    """Was ``dispatch_id`` minted by the panel lane? A non-string or empty id is not."""
    return isinstance(dispatch_id, str) and dispatch_id.strip().startswith(PANEL_LANE_DISPATCH_PREFIXES)


def _drop_panel_lane(
    by_provider: Dict[str, List[Dict[str, Any]]],
) -> Tuple[Dict[str, List[Dict[str, Any]]], Dict[str, int]]:
    """Split panel-lane attempts out of ``by_provider``: (kept, excluded count per provider)."""
    kept: Dict[str, List[Dict[str, Any]]] = {}
    excluded: Dict[str, int] = {}
    for provider, records in by_provider.items():
        rest = [r for r in records if not is_panel_lane_dispatch(r.get("dispatch_id"))]
        if len(rest) != len(records):
            excluded[provider] = len(records) - len(rest)
        if rest:
            kept[provider] = rest
    return kept, excluded


def _attempt_identity(record: Dict[str, Any]) -> Optional[Tuple[str, str, int, str]]:
    """The (project, dispatch, attempt, provider) key one attempt is known by.

    ``None`` when the line names no dispatch or no valid attempt: such a line
    cannot be paired with another vocabulary's line, so it stands on its own.
    An absent or empty attempt reads as attempt 1 — the same convention
    ``ledger_end_line`` uses; a present but malformed one (a bool, a
    non-integer, a zero) belongs to no attempt at all and is not folded into
    attempt 1.
    """
    dispatch_id = str(record.get("dispatch_id") or "").strip()
    if not dispatch_id:
        return None
    attempt = record.get("attempt")
    if attempt is None or (isinstance(attempt, str) and not attempt.strip()):
        attempt = 1
    elif isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
        return None
    return (
        str(record.get("project_id") or "").strip(),
        dispatch_id,
        attempt,
        str(record.get("provider") or "").strip(),
    )


def _provider_attempts(
    lines: List[str], providers: Optional[List[str]],
) -> Dict[str, List[Dict[str, Any]]]:
    """The clean end-of-attempt records per provider, ONE per attempt.

    ADR-045 §2: one attempt can be closed twice on the ledger — once by the
    legacy completion family and once by a ``dispatch_finished`` line. The two
    lines are one attempt, so both may not occupy the exhaustion window: two
    failed attempts written in both vocabularies would otherwise fill a
    three-attempt threshold and halt the chain. Within a group that has a
    lifecycle line the lifecycle line wins (it is the newer contract; the last
    one wins if the group holds several) and the group's legacy lines are the
    restatements of that same end. A ``failure_class`` only a legacy line names
    is kept, because both lines describe the same attempt and the field is
    evidence, not an end.

    A group with only legacy lines is left alone: the legacy vocabulary does
    not track attempts, so several lines under one ``dispatch_id`` are several
    attempts (a retry), not one attempt written repeatedly.

    A ``dispatch_finished`` record's status is its ``end_state`` projection
    (``ledger_end_line.end_status``), never its raw ``status`` field; an
    absent, malformed or unknown ``end_state`` yields no attempt at all.
    """
    candidates: List[
        Tuple[str, Dict[str, Any], bool, Optional[Tuple[str, str, int, str]]]
    ] = []
    for line in lines:
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        event_type = d.get("event_type")
        if event_type not in _ATTEMPT_EVENT_TYPES:
            continue
        provider = d.get("provider")
        if not provider or (provider == UNKNOWN and event_type == DISPATCH_FINISHED_EVENT_TYPE):  # names no lane
            continue
        if providers is not None and provider not in providers:
            continue
        lifecycle = event_type == DISPATCH_FINISHED_EVENT_TYPE
        raw_status = end_status(d) if lifecycle else d.get("status")
        status = str(raw_status or "").strip().lower()
        if status in SUCCESS_STATUSES:
            norm = "success"
        elif status in HARD_FAILURE_STATUSES:
            norm = "failure"
        else:
            continue
        candidates.append((
            provider,
            {
                "status": norm,
                "failure_class": d.get("failure_class"),
                "timestamp": d.get("timestamp"),
                "dispatch_id": d.get("dispatch_id"),
            },
            lifecycle,
            _attempt_identity(d),
        ))

    groups: Dict[Tuple[str, str, int, str], List[int]] = {}
    for index, (_, _, _, key) in enumerate(candidates):
        if key is not None:
            groups.setdefault(key, []).append(index)

    dropped: Set[int] = set()
    for indexes in groups.values():
        lifecycle_indexes = [i for i in indexes if candidates[i][2]]
        if not lifecycle_indexes:
            continue
        winner = lifecycle_indexes[-1]
        winner_record = candidates[winner][1]
        for index in indexes:
            if index == winner:
                continue
            dropped.add(index)
            record = candidates[index][1]
            if not winner_record["failure_class"] and record["failure_class"]:
                winner_record["failure_class"] = record["failure_class"]

    by_provider: Dict[str, List[Dict[str, Any]]] = {}
    for index, (provider, record, _, _) in enumerate(candidates):
        if index in dropped:
            continue
        by_provider.setdefault(provider, []).append(record)
    return by_provider


def check_provider_exhausted(
    receipts_path: Optional[Path] = None,
    *,
    providers: Optional[List[str]] = None,
    threshold: int = DEFAULT_EXHAUSTION_THRESHOLD,
    tail_lines: int = DEFAULT_RECEIPT_TAIL_LINES,
    exclude_panel_lane: bool = False,
) -> StopConditionResult:
    """A provider/lane refuses structurally (example live on the ledger since
    2026-09-03: kimi's weekly quota, HTTP 403 access_terminated_error).

    Per provider seen in the last ``tail_lines`` receipt-ledger lines, this
    looks at the most recent ``threshold`` clean attempts (status normalized
    to success/failure via receipt_verdict.py's canonical
    SUCCESS_STATUSES/HARD_FAILURE_STATUSES vocabulary — genuinely ambiguous
    values like "unknown"/"no_signal"/"in_progress"/"" are excluded from the
    timeline rather than guessed either way) and triggers only when ALL of
    them are exhaustion-class failures. A single success in that window
    clears the streak.

    One attempt is one slot. ADR-045 §2 lets an attempt be closed by both a
    legacy completion line and a ``dispatch_finished`` line; ``_provider_attempts``
    resolves those two into the one end record of that attempt before the
    window is taken, so repetition of one attempt cannot fill the threshold.
    A ``dispatch_finished`` line is read through its ``end_state`` projection,
    never its raw status.

    Behavior note: HARD_FAILURE_STATUSES is wider than {"failed", "failure"}
    — it also carries "error", "blocked", "timeout", "contract_invalid".
    Those now count as real (non-exhaustion) "failure" attempts instead of
    being skipped as ambiguous. That is strictly more correct for this
    check: a "timeout" or "contract_invalid" receipt IS a definite, legible
    outcome (just not an exhaustion one), so it should occupy a window slot
    and correctly dilute/break a would-be exhaustion streak — the same way a
    success does — rather than being invisible to the measurement. The
    practical effect is fewer false UNMEASURABLE verdicts (more real
    attempts are now recognized) without weakening the TRIGGERED condition,
    which still requires the failure_class itself to be exhaustion-specific.

    ``exclude_panel_lane`` (OI-1800, operator decision 2026-11-14): attempts
    whose dispatch id carries a PANEL_LANE_DISPATCH_PREFIXES prefix leave the
    window, so dead panel or plan-gate seats cannot halt a build or gate
    dispatch on a healthy build lane. The count left out per provider is on
    ``evidence["panel_lane_excluded"]``. False (the default) counts every
    attempt: a panel dispatch itself, and a caller without a dispatch.
    """
    check_id = "provider_exhausted"
    if receipts_path is not None:
        resolved_path = Path(receipts_path)
    else:
        try:
            resolved_path = _resolve_state_dir() / "t0_receipts.ndjson"
        except StateDirUnresolvable as exc:
            return _unmeasurable(check_id, f"kon state-dir niet resolven: {exc}")

    if not resolved_path.is_file():
        return _unmeasurable(check_id, f"receipts-bestand ontbreekt: {resolved_path}")

    try:
        lines = _tail_lines(resolved_path, tail_lines)
    except OSError as exc:
        return _unmeasurable(check_id, f"receipts-bestand niet leesbaar: {exc}")

    by_provider = _provider_attempts(lines, providers)
    excluded: Dict[str, int] = {}
    if exclude_panel_lane:
        by_provider, excluded = _drop_panel_lane(by_provider)

    if not by_provider:
        return _unmeasurable(
            check_id, f"geen bruikbare provider-attempts gevonden in laatste {tail_lines} regels",
            panel_lane_excluded=excluded,
        )

    sub_results: List[StopConditionResult] = []
    for provider, records in by_provider.items():
        sub_id = f"{check_id}:{provider}"
        if len(records) < threshold:
            sub_results.append(
                _unmeasurable(sub_id, f"minder dan {threshold} attempts voor '{provider}' in venster ({len(records)})", provider=provider, attempts=len(records))
            )
            continue
        window = records[-threshold:]
        if all(r["status"] == "failure" and r["failure_class"] in EXHAUSTION_FAILURE_CLASSES for r in window):
            sub_results.append(
                _triggered(
                    sub_id,
                    f"laatste {threshold} attempts voor '{provider}' allemaal exhaustion-failures ({window[-1]['failure_class']})",
                    provider=provider, window=window,
                )
            )
        else:
            sub_results.append(
                _clear(sub_id, f"laatste {threshold} attempts voor '{provider}' niet allemaal exhaustion-failures", provider=provider, window=window)
            )

    result = _combine(check_id, sub_results, sub_key="per_provider")
    result.evidence["panel_lane_excluded"] = excluded
    return result


# ── Check 4: E6 — repeated gate-failure cause ───────────────────────────────

_INFRA_FAIL_STATUSES = frozenset({"failed", "fail", "unavailable", "not_executable"})

# Reasons that mean "the gate was never built" — no runner file exists on
# disk for it — as opposed to "the gate ran (or tried to) and failed"
# (provider_not_installed, gate_execution_degenerate). Those two are real
# operational failures the same runner can recover from on a later attempt;
# a missing runner file cannot self-heal by retrying, so a streak of it is
# not evidence of a recurring failure — it is a standing configuration gap
# (OI-1693: a gate requested in the routing paths but never shipped).
_UNBUILT_GATE_REASONS = frozenset({"gate_runner_missing"})

# Reasons that mean "an EXTERNAL, time-boxed condition refused the run" — the
# provider's quota or credit is spent, its model is full, or GitHub's rate limit is hit. Excluded from the streak for the same
# reason _UNBUILT_GATE_REASONS is, and the reverse of it: a missing runner
# cannot self-heal by retrying, and a quota refusal heals by ITSELF, at a date
# the provider usually states out loud.
#
# Measured 2026-09-17 (D-gate-quota-105245): codex hit its ChatGPT weekly
# limit, three consecutive PRs (#1126/#1127/#1128) recorded the refusal, and
# E6 read three identical causes as systemic and halted every dispatch in
# mission-control. The provider's own text named both the cause and its end
# ("try again at Sep 19th, 2026 10:11 AM"). Three readings of one external
# outage is not three failures of this fabric, and halting on it stays broken
# for as long as the quota window lasts — while the takeover chain is already
# the designed response to exactly this state.
#
# This does NOT weaken E6 on anything else: the threshold is unchanged, and a
# gate failing three times for any reason the fabric itself owns still
# triggers. Only the cause the fabric cannot fix by stopping is excluded, and
# it is still reported loudly (a non-triggering notice, never a silent skip).
_EXTERNAL_TRANSIENT_GATE_REASONS = frozenset({
    QUOTA_REFUSAL_REASON, GATE_GITHUB_RATE_LIMITED_REASON, GATE_MODEL_AT_CAPACITY_REASON,
    GATE_EMPTY_PR_DIFF_REASON,  # the PR has no change; stopping the fabric cannot add one
})

# A rejection that carries no finding at all (ADR-080 besluit 4) is booked as
# ``unavailable`` with this reason. It is no verdict, so it is no recurring
# cause either: excluded from the streak (it neither counts toward it nor
# breaks it) and reported loudly in its own bucket.
_VERDICT_WITHOUT_FINDINGS_REASONS = frozenset({VERDICT_WITHOUT_FINDINGS})

DEFAULT_REPEAT_THRESHOLD = 3


def _is_synthetic_verdict_entry(finding: Any) -> bool:
    """True only for a dict whose message positively starts with the prefix."""
    if not isinstance(finding, dict):
        return False
    message = finding.get("message")
    return isinstance(message, str) and message.startswith(VERDICT_ENTRY_PREFIX)


def _file_causes(findings: Any) -> Set[str]:
    """``file:<path>`` for every finding with a usable ``file_path``."""
    if not isinstance(findings, list):
        return set()
    causes: Set[str] = set()
    for finding in findings:
        path = finding.get("file_path") if isinstance(finding, dict) else None
        if isinstance(path, str) and path.strip():
            causes.add(f"file:{path.strip()}")
    return causes


def _gate_result_cause(record: Dict[str, Any]) -> Optional[FrozenSet[str]]:
    """Set of atomic causes for a review_gates/results/*.json record, or None
    for a clean pass (or an outcome this can't classify either way).

    Two blocked shapes exist in that store:
      - an infra-level non-run (status in {failed, fail, unavailable,
        not_executable}) carrying a ``reason`` enum (e.g.
        "provider_not_installed", "gate_execution_degenerate") — the exact
        shape the role file's own E6 example (Legacy path gate tripping on a
        literal string) would produce. Cause: ``{"reason:<enum>"}``.
      - a completed run with non-empty ``blocking_findings``. The cause is the
        set of ``file:<file_path>`` entries of the blocking findings, never
        the message text (a model words the same finding differently every
        time; OI-2074). A blocking finding without a usable ``file_path``
        contributes the legacy ``blocking_findings`` cause, so a run that
        names no file can still trip E6.
      - the same completed run whose ONLY blocking entries are the synthetic
        ``failure_classification.VERDICT_ENTRY_PREFIX`` entry (a ``fail`` verdict with
        advisory findings only, OI-1938). That entry names no file and is
        identical on every such PR, so it is no cause. The cause is then the
        set of ``file:<file_path>`` of the record's ADVISORY findings that
        carry a usable path. Without any, the legacy ``blocking_findings``
        cause stays.
    """
    status = record.get("status")
    if status in _INFRA_FAIL_STATUSES:
        reason = record.get("reason")
        return frozenset({f"reason:{reason}"}) if reason else None
    if status == "completed":
        findings = record.get("blocking_findings")
        if not findings:
            return None
        if all(_is_synthetic_verdict_entry(f) for f in findings):
            advisory_causes = _file_causes(record.get("advisory_findings"))
            if advisory_causes:
                return frozenset(advisory_causes)
        causes = set()
        for finding in findings:
            path = finding.get("file_path") if isinstance(finding, dict) else None
            if isinstance(path, str) and path.strip():
                causes.add(f"file:{path.strip()}")
            else:
                causes.add("blocking_findings")
        return frozenset(causes)
    return None


def _classify_gate_record(record: Dict[str, Any]) -> Tuple[str, Optional[FrozenSet[str]]]:
    """Bucket one review_gates result for E6: ``unbuilt``, ``exhausted``,
    ``no_verdict`` or ``counted``.

    _gate_result_cause reports what the record honestly says, for any
    infra-fail reason alike (for an advisory-only rejection that is the
    advisory files, not the synthetic verdict entry). The POLICY choice of which causes count toward a
    repeating-failure streak belongs here, not in that helper. Two causes are
    excluded, for opposite reasons, and each keeps its OWN bucket so the two
    stay distinguishable in the output:
      - gate_runner_missing: the gate was never built, so it cannot recover
        on retry — a standing configuration gap (OI-1693).
      - an outside limit (a reviewer's quota refusal, a full model, or
        GitHub's rate limit): an external, time-boxed condition that recovers BY ITSELF,
        usually at a stated time (D-gate-quota-105245). Halting on it stays
        broken for exactly as long as that window lasts.
      - verdict_without_findings: a rejection with zero findings is no
        verdict and no recurring cause (ADR-080 besluit 4); bucket
        ``no_verdict``.
    All three are reported as loud, non-triggering notices — excluded from the
    streak, never silently dropped.
    """
    cause = _gate_result_cause(record)
    cause_reason = None
    if cause is not None and len(cause) == 1:
        (only,) = cause
        if only.startswith("reason:"):
            cause_reason = only[len("reason:") :]
    if cause_reason in _UNBUILT_GATE_REASONS:
        return "unbuilt", cause
    if cause_reason in _EXTERNAL_TRANSIENT_GATE_REASONS:
        return "exhausted", cause
    if cause_reason in _VERDICT_WITHOUT_FINDINGS_REASONS:
        return "no_verdict", cause
    return "counted", cause


def _gate_window_result(
    check_id: str,
    gate: str,
    entries: List[Tuple[datetime, Any, Optional[FrozenSet[str]]]],
    n: int,
) -> StopConditionResult:
    """Window check for one gate: do the last ``n`` results share a cause?"""
    sub_id = f"{check_id}:{gate}"
    entries.sort(key=lambda e: e[0])
    if len(entries) < n:
        return _unmeasurable(sub_id, f"minder dan {n} geordende resultaten voor gate '{gate}' ({len(entries)})", gate=gate, count=len(entries))
    window = entries[-n:]
    cause_sets = [c for (_, _, c) in window]
    causes = [sorted(c) if c is not None else None for c in cause_sets]
    prs = [pr for (_, pr, _) in window]
    # One cause shared by every PR in the window trips E6, also when the
    # PRs carry other findings besides (OI-2074).
    common: FrozenSet[str] = frozenset()
    if all(c is not None for c in cause_sets):
        common = frozenset.intersection(*cause_sets)
    if common:
        shared = ", ".join(sorted(common))
        return _triggered(
            sub_id,
            f"laatste {n} PR's op gate '{gate}' allemaal geblokkeerd door dezelfde oorzaak ({shared}) (E6)",
            gate=gate, cause=sorted(common)[0], common_causes=sorted(common), prs=prs,
        )
    return _clear(sub_id, f"laatste {n} PR's op gate '{gate}' niet allemaal dezelfde blokkade-oorzaak", gate=gate, causes=causes, prs=prs)


def _excluded_gate_notices(
    check_id: str,
    unbuilt_gate_records: Dict[str, List[Tuple[datetime, Any]]],
    exhausted_gate_records: Dict[str, List[Tuple[datetime, Any, str]]],
    no_verdict_gate_records: Optional[Dict[str, List[Tuple[datetime, Any]]]] = None,
) -> List[StopConditionResult]:
    """Loud, non-triggering notices for the records kept out of the streak.

    Absence must be loud: a gate requested with no runner on disk is a
    standing configuration gap, not a recurring failure (OI-1693). Same shape,
    different cause: an outside limit that ends by itself. A quota/credit
    refusal is answered by the review-gate takeover chain
    (VNX_REVIEW_GATE_TAKEOVER_CHAIN), a GitHub rate limit by running the
    request again after the reset; neither is a stop condition. Both are
    _unmeasurable-shaped, a status that can never tip _combine's verdict to
    TRIGGERED, so each is a loud non-event, never a silent one or a halt.
    A third bucket, ``no_verdict`` (reason ``verdict_without_findings``), is a
    rejection that named nothing: no verdict, so no recurring cause.
    """
    notices: List[StopConditionResult] = []
    for gate, records in unbuilt_gate_records.items():
        records.sort(key=lambda r: r[0])
        newest_pr = records[-1][1]
        notices.append(
            _unmeasurable(
                f"{check_id}:unbuilt:{gate}",
                f"gate '{gate}' wordt aangevraagd maar heeft geen runner "
                f"(reason:gate_runner_missing, {len(records)}x gezien, meest recente PR #{newest_pr})",
                gate=gate, reason="gate_runner_missing", count=len(records), newest_pr=newest_pr,
            )
        )
    for gate, records in exhausted_gate_records.items():
        records.sort(key=lambda r: r[0])
        newest_pr = records[-1][1]
        notices.append(
            _unmeasurable(
                f"{check_id}:quota:{gate}",
                f"gate '{gate}' werd geweigerd door een externe limiet (quota van de reviewer, vol model of GitHub rate limit) "
                f"({', '.join(sorted({'reason:' + r for _, _, r in records}))}, {len(records)}x gezien, meest recente PR #{newest_pr}) "
                f"— externe, tijdelijke oorzaak, telt niet mee als systemische herhaling",
                gate=gate, reason=records[-1][2], count=len(records), newest_pr=newest_pr,
            )
        )
    for gate, records in (no_verdict_gate_records or {}).items():
        records.sort(key=lambda r: r[0])
        newest_pr = records[-1][1]
        notices.append(
            _unmeasurable(
                f"{check_id}:{VERDICT_WITHOUT_FINDINGS}:{gate}",
                f"gate '{gate}' wees af zonder bevinding "
                f"(reason:{VERDICT_WITHOUT_FINDINGS}, {len(records)}x gezien, meest recente PR #{newest_pr}) "
                f"— geen uitkomst en geen terugkerende oorzaak, telt niet mee in de reeks",
                gate=gate, reason=VERDICT_WITHOUT_FINDINGS, count=len(records), newest_pr=newest_pr,
            )
        )
    return notices


def check_repeated_gate_failure_cause(
    results_dir: Optional[Path] = None,
    *,
    n: int = DEFAULT_REPEAT_THRESHOLD,
    gates: Optional[List[str]] = None,
) -> StopConditionResult:
    """E6: three consecutive PRs blocked by the same recurring CI/gate issue.

    Reads ``review_gates/results/pr-<n>-<gate>.json`` (one file per PR+gate
    pair; a rerun overwrites it, so a single retried PR never inflates a
    streak). Per gate, orders by ``recorded_at`` (a record with a missing or
    unparseable timestamp is excluded — order-unknown, never guessed, mirrors
    OI-1613's rule) and checks whether the last ``n`` results for that gate
    all carry the same non-null cause.

    A record whose cause is ``reason:<r>`` with ``r`` in
    ``_UNBUILT_GATE_REASONS`` (i.e. ``gate_runner_missing``) never enters
    that streak — see the constant's docstring for why. Such records are
    tracked separately and surfaced as a non-triggering, ``_unmeasurable``-
    shaped notice per gate instead (OI-1693): the absence of a runner is
    reported loudly, exactly once per gate, but can never flip this check to
    TRIGGERED.
    """
    check_id = "repeated_gate_failure_cause"
    if results_dir is not None:
        resolved_dir = Path(results_dir)
    else:
        try:
            resolved_dir = _resolve_state_dir() / "review_gates" / "results"
        except StateDirUnresolvable as exc:
            return _unmeasurable(check_id, f"kon state-dir niet resolven: {exc}")

    if not resolved_dir.is_dir():
        return _unmeasurable(check_id, f"resultaten-map ontbreekt: {resolved_dir}")

    try:
        files = sorted(resolved_dir.glob("pr-*.json"))
    except OSError as exc:
        return _unmeasurable(check_id, f"resultaten-map niet leesbaar: {exc}")

    by_gate: Dict[str, List[Tuple[datetime, Any, Optional[FrozenSet[str]]]]] = {}
    unbuilt_gate_records: Dict[str, List[Tuple[datetime, Any]]] = {}
    exhausted_gate_records: Dict[str, List[Tuple[datetime, Any, str]]] = {}
    no_verdict_gate_records: Dict[str, List[Tuple[datetime, Any]]] = {}
    for fp in files:
        try:
            d = json.loads(fp.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        gate = d.get("gate")
        if not gate:
            continue
        if gates is not None and gate not in gates:
            continue
        ts = _parse_iso(d.get("recorded_at"))
        if ts is None:
            continue
        bucket, cause = _classify_gate_record(d)
        if bucket == "unbuilt":
            unbuilt_gate_records.setdefault(gate, []).append((ts, d.get("pr_number")))
        elif bucket == "exhausted":
            exhausted_gate_records.setdefault(gate, []).append((ts, d.get("pr_number"), d["reason"]))
        elif bucket == "no_verdict":
            no_verdict_gate_records.setdefault(gate, []).append((ts, d.get("pr_number")))
        else:
            by_gate.setdefault(gate, []).append((ts, d.get("pr_number"), cause))

    if not by_gate and not unbuilt_gate_records and not exhausted_gate_records and not no_verdict_gate_records:
        return _unmeasurable(check_id, "geen bruikbare gate-resultaten met geldige recorded_at gevonden")

    sub_results: List[StopConditionResult] = [
        _gate_window_result(check_id, gate, entries, n) for gate, entries in by_gate.items()
    ]
    sub_results.extend(_excluded_gate_notices(check_id, unbuilt_gate_records, exhausted_gate_records, no_verdict_gate_records))
    return _combine(check_id, sub_results, sub_key="per_gate")


# ── Ledger label <-> spec-provider/gate scoping (OI-1694) ───────────────────
#
# check_provider_exhausted/check_repeated_gate_failure_cause measure BROADLY
# — run_all_checks below never threads providers=/gates= through them, on
# purpose: filtering AT MEASUREMENT TIME would throw away the wide reading a
# WARN needs (a dead kimi lane must stay visible in a claude-dispatch's
# output, not vanish). Whether a TRIGGERED sub-result actually matters to
# ONE dispatch is a decision the CALLER (the dispatch door) makes AFTER
# measuring, using the maps below. They live here — not in dispatch_cli.py —
# because the vocabulary they encode (which raw ledger labels a
# spec-provider/gate corresponds to) is a fact about how THIS module reads
# the ledger, not about the door.
#
# Measured on the last 5000 t0_receipts.ndjson lines of this project
# (2026-09-08): claude_code 1269 | claude 1237 | deepseek-harness 449 |
# glm-harness 417 | kimi 283 | codex 244 | unknown 60 | codex_cli 43 |
# deepseek 41 | gemini_cli 7 | anthropic 3 — plus free text ("Moonshot AI
# (Kimi Code CLI)", a line containing only "`."). Anything not accounted for
# below is exactly that free-text/unknown tail; see
# ledger_label_is_relevant's fail-closed handling of it.

PROVIDER_LEDGER_ALIASES: Dict[str, FrozenSet[str]] = {
    "auto": frozenset(),  # not yet resolved to a real provider — never a positive match on its own
    "claude": frozenset({"claude", "claude_code", "anthropic"}),
    "codex": frozenset({"codex", "codex_cli"}),
    "kimi": frozenset({"kimi"}),
    "gemini": frozenset({"gemini", "gemini_cli"}),
    "litellm:deepseek": frozenset({"deepseek"}),
    "litellm:zai": frozenset({"glm-harness"}),  # benchmark-baseline only; prod GLM ledger label is glm-harness too
    "litellm:moonshot": frozenset({"kimi"}),  # benchmark-baseline only; prod kimi ledger label is kimi too
    "deepseek-harness": frozenset({"deepseek-harness"}),
    "glm-harness": frozenset({"glm-harness"}),
    "local-gemma": frozenset({"local-gemma"}),
}

_ALL_KNOWN_LEDGER_PROVIDER_LABELS: FrozenSet[str] = frozenset().union(*PROVIDER_LEDGER_ALIASES.values())

GATE_LEDGER_PROVIDERS: Dict[str, FrozenSet[str]] = {
    "codex_gate": frozenset({"codex", "codex_cli"}),
    "claude_github_optional": frozenset(),  # runs on gh, no model provider — explicit, not absent
    "ci_gate": frozenset(),  # runs on gh, no model provider — explicit, not absent
    "wiring_gate": frozenset(),  # runs on gh, no model provider — explicit, not absent
    "kimi_gate": frozenset({"kimi"}),
    "glm_gate": frozenset({"glm-harness"}),
    "deepseek_gate": frozenset({"deepseek-harness"}),  # GATE_PROVIDERS lane name; 449 ledger rows carry this label
    "claude_gate": frozenset({"claude", "claude_code", "anthropic"}),  # claude_gate_lane books provider "claude"
}


def ledger_label_is_relevant(label: str, spec_providers: Set[str]) -> bool:
    """Is a raw ledger provider ``label`` (e.g. "kimi", "claude_code")
    relevant to a dispatch whose scope is ``spec_providers``?

    True when ``label`` falls, via PROVIDER_LEDGER_ALIASES, inside the union
    of what ``spec_providers`` covers. ALSO true when ``label`` does not
    appear in ANY alias set at all: unrecognized ledger vocabulary (free
    text, a future provider, a typo) can never be positively proven
    unrelated to this dispatch, so it stays relevant. Fail-closed — a missed
    match here means the brake does not fire when it should, the opposite
    and worse failure than firing one time too many.
    """
    relevant_labels: Set[str] = set()
    for provider in spec_providers:
        relevant_labels |= PROVIDER_LEDGER_ALIASES.get(provider, frozenset())
    if label in relevant_labels:
        return True
    return label not in _ALL_KNOWN_LEDGER_PROVIDER_LABELS


def triggered_entity_labels(result: StopConditionResult, *, sub_key: str, entity_field: str) -> Set[str]:
    """Entity labels (provider or gate names) of the TRIGGERED sub-results
    folded into a combined check's ``evidence[sub_key]`` (see ``_combine``).

    Lets a caller scope a blocking-eligible TRIGGERED verdict down to the
    entities that actually fired, instead of the bare fact that some
    sub-result did.
    """
    sub = result.evidence.get(sub_key) or {}
    labels: Set[str] = set()
    for sub_result in sub.values():
        if sub_result.get("status") != CheckStatus.TRIGGERED.value:
            continue
        entity = sub_result.get("evidence", {}).get(entity_field)
        if entity:
            labels.add(entity)
    return labels


# ── Orchestration + halt.json ───────────────────────────────────────────────

HALT_FILENAME = "halt.json"

ALL_CHECK_IDS = (
    "main_ci_red",
    "gh_auth_dead",
    "provider_exhausted",
    "repeated_gate_failure_cause",
    "morning_pause",
)


def run_all_checks(
    *,
    state_dir: Optional[Path] = None,
    project_root: Optional[Path] = None,
    write_halt: bool = True,
    exclude_panel_lane: bool = False,
) -> List[StopConditionResult]:
    """Run all four stop-condition checks. When any is TRIGGERED and
    ``write_halt`` is true, write/overwrite ``halt.json`` in ``state_dir``.
    ``exclude_panel_lane`` is passed to check_provider_exhausted (OI-1800).

    Never raises: each check function is itself fail-closed-to-unmeasurable,
    never fail-open-to-clear. When the state dir cannot be resolved at all
    (no explicit ``state_dir`` and ``_resolve_state_dir`` raises
    StateDirUnresolvable), the two ledger-backed checks report UNMEASURABLE
    and halt.json is not written — there is no canonical location left to
    write it to, and no repo-local guess is taken instead.
    """
    resolved_state_dir: Optional[Path]
    if state_dir is not None:
        resolved_state_dir = Path(state_dir)
    else:
        try:
            resolved_state_dir = _resolve_state_dir()
        except StateDirUnresolvable:
            resolved_state_dir = None

    resolved_root = Path(project_root) if project_root is not None else _default_project_root()

    if resolved_state_dir is not None:
        provider_result = check_provider_exhausted(
            resolved_state_dir / "t0_receipts.ndjson", exclude_panel_lane=exclude_panel_lane,
        )
        gate_result = check_repeated_gate_failure_cause(resolved_state_dir / "review_gates" / "results")
    else:
        provider_result = _unmeasurable("provider_exhausted", "state-dir niet resolvbaar: geen locatie voor t0_receipts.ndjson")
        gate_result = _unmeasurable("repeated_gate_failure_cause", "state-dir niet resolvbaar: geen locatie voor review_gates/results")

    results = [
        check_main_ci_red(resolved_root, state_dir=resolved_state_dir),
        check_gh_auth_dead(),
        provider_result,
        gate_result,
        check_morning_pause(resolved_state_dir),
    ]

    if write_halt and resolved_state_dir is not None and any(r.status == CheckStatus.TRIGGERED for r in results):
        write_halt_file(resolved_state_dir, results)

    return results


def write_halt_file(
    state_dir: Path,
    results: List[StopConditionResult],
    *,
    scoped_out: Sequence[StopConditionResult] = (),
    scope: Optional[Dict[str, Any]] = None,
) -> Path:
    """Write ``halt.json`` atomically (tmp file + os.replace via atomic_io).

    This module only ever WRITES halt.json on a trigger — it never clears an
    existing one. Recovery (deciding the operator has addressed the halt and
    the chain may resume) is a deliberate, separate action, not something a
    measurement pass should do implicitly.

    ``scoped_out`` holds TRIGGERED results the door measured as provably
    unrelated to the dispatch (they never block). They are NOT listed in
    ``triggered``; they get their own ``scoped_out`` list (with the ``scope``
    they were measured against) and are marked ``"scope": "scoped_out"`` in
    ``all_checks``. ``CheckStatus`` is deliberately unchanged.
    """
    from atomic_io import atomic_write_json

    state_dir = Path(state_dir)
    halt_path = state_dir / HALT_FILENAME
    scoped_ids = {id(r) for r in scoped_out}
    all_checks = []
    for r in results:
        entry = r.to_dict()
        if id(r) in scoped_ids:
            entry["scope"] = "scoped_out"
        all_checks.append(entry)
    payload = {
        "halted_at": _utc_now_iso(),
        "triggered": [r.to_dict() for r in results if r.status == CheckStatus.TRIGGERED and id(r) not in scoped_ids],
        "scoped_out": [{**r.to_dict(), "scope": dict(scope or {})} for r in scoped_out],
        "all_checks": all_checks,
    }
    atomic_write_json(halt_path, payload)
    return halt_path


def main(argv: Optional[List[str]] = None) -> int:
    """CLI entrypoint: run all checks, print JSON, exit 1 iff any triggered."""
    import argparse

    parser = argparse.ArgumentParser(description="Measure T0 autonomous-chain stop-conditions (E1/E4/provider-exhaustion/E6).")
    parser.add_argument("--state-dir", default=None, help="override VNX_STATE_DIR resolution")
    parser.add_argument("--no-write-halt", action="store_true", help="measure only, never write halt.json")
    args = parser.parse_args(argv)

    state_dir = Path(args.state_dir) if args.state_dir else None
    results = run_all_checks(state_dir=state_dir, write_halt=not args.no_write_halt)
    print(json.dumps([r.to_dict() for r in results], indent=2, default=str))
    return 1 if any(r.status == CheckStatus.TRIGGERED for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
