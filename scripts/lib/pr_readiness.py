#!/usr/bin/env python3
"""pr_readiness.py — what does this PR still need before it can merge?

The question a human answered by hand fourteen times in one night: which of
the fourteen branch-protection contexts are present, which review gates the
obligation demands, whether each gate record sits on the CURRENT head, whether
its report exists, and whether record and report contradict each other. Each
pass took several ``gh`` calls plus a throwaway Python block.

None of the underlying answers are new. This module deliberately reuses the
implementations that already decide them, rather than growing a second
opinion beside each one:

  contexts        ``ci_contexts.evaluate_commit`` (required-vs-actual, with
                  "not created yet" separated from "never created")
  declared gates  ``gate_obligations.declared_gates_for_pr`` (the door's own
                  obligation record, the same join ``pr_merge`` uses)
  gate evidence   ``review_seat_evaluation.evaluate_review_seats``, the seat
                  evaluation the merge door runs (every seat of the project's
                  review stack filled by a distinct reviewer on this head:
                  terminal, contract_hash + report_path non-empty, report on
                  disk, verdict passes, report does not contradict it; and no
                  review peer on the head that rejected it, in its JSON or in
                  its report)

What is new is only the aggregation, the cost of closing each gap, and the
refusal to round anything unmeasured up to green.

Fail-loud is the whole point. Every section that cannot be measured yields
:data:`VERDICT_UNMEASURABLE`, never ``READY``. "I could not look" and "I
looked and it is fine" are the two answers this report exists to keep apart —
counting only what is present is exactly how #1691 read as nine green passes
while five required contexts had never been created.
"""

from __future__ import annotations

import json
import subprocess
import sys as _sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

_LIB_DIR = Path(__file__).resolve().parent
_SCRIPTS_DIR = _LIB_DIR.parent
for _p in (str(_LIB_DIR), str(_SCRIPTS_DIR)):
    if _p not in _sys.path:
        _sys.path.insert(0, _p)

import ci_contexts  # noqa: E402
import forge  # noqa: E402
from dispatch_spec import Gate  # noqa: E402

VERDICT_READY = "READY"
VERDICT_NOT_READY = "NOT READY"
VERDICT_UNMEASURABLE = "UNMEASURABLE"

#: PR fields the report needs. ``mergeable``/``mergeStateStatus`` are reported
#: verbatim, including GitHub's "UNKNOWN" — that value means the background
#: mergeability job has not finished, not that the PR is fine.
_PR_FIELDS = (
    "number,state,isDraft,title,headRefName,headRefOid,baseRefName,"
    "mergeable,mergeStateStatus"
)


@dataclass(frozen=True)
class GateCost:
    """What closing one gate gap actually costs, in a runnable form."""

    command: str
    lane: str
    usd: Optional[str] = None
    note: str = ""

    def describe(self, pr_number: int, head_sha: str) -> str:
        price = self.usd or "no USD cost"
        line = f"{self.command.format(pr=pr_number)} — {self.lane}, {price}"
        if self.note:
            line += f" ({self.note})"
        return line


#: Cost per gate, keyed on the CLOSED ``Gate`` enum. Every member has an entry
#: and ``test_pr_readiness.py`` pins that: a gate added to the enum without a
#: cost entry would otherwise be reported as "run it" with no idea what running
#: it takes — which is the half of the question that made the manual count slow.
#:
#: The USD band on the OpenRouter lanes is the operator's measured range, not a
#: list price: a gate run costs 1.3–2.8 USD, not the 0.4 an earlier estimate
#: assumed.
GATE_COST: Dict[str, GateCost] = {
    Gate.GLM_GATE.value: GateCost(
        command="python3 scripts/review_gate_manager.py execute --gate glm_gate --pr {pr}",
        lane="glm-harness → litellm :4141 → OpenRouter",
        usd="~1.3–2.8 USD",
        note="governed lane entry (C6 step 3); request --review-stack glm_gate first, then "
             "source ~/.config/vnx/provider-usage.env in the same subshell; glm-5.2 only",
    ),
    Gate.DEEPSEEK_GATE.value: GateCost(
        command="python3 scripts/review_gate_manager.py execute --gate deepseek_gate --pr {pr}",
        lane="deepseek-harness → DeepSeek API",
        usd="API credit, 1.32 in / 3.96 out per Mtok",
        note="governed lane entry (OI-1984); request --review-stack deepseek_gate first; "
             "deepseek-v4-pro peak tariff per wave7_models.yaml; seat 2 of the default stack since 2026-11-11",
    ),
    Gate.CLAUDE_GATE.value: GateCost(
        command="python3 scripts/review_gate_manager.py execute --gate claude_gate --pr {pr}",
        lane="claude CLI headless (claude_gate_lane), operator's subscription",
        usd="subscription",
        note="R7 (2026-10-22); request --review-stack claude_gate first; sonnet, no ANTHROPIC_BASE_URL "
             "and no ANTHROPIC_API_KEY in its env; last link of the default chain, after deepseek",
    ),
    Gate.KIMI_GATE.value: GateCost(
        command="python3 scripts/review_gate_manager.py execute --gate kimi_gate --pr {pr}",
        lane="kimi CLI (OAuth)",
        usd="subscription",
        note="governed lane entry (C6 step 3); request --review-stack kimi_gate first; "
             "kimi-via-cli-only: never the Moonshot API",
    ),
    Gate.CODEX_GATE.value: GateCost(
        command="python3 scripts/review_gate_manager.py request-and-execute --gate codex_gate --pr {pr}",
        lane="codex CLI",
        usd="subscription",
        note="rate-limited; operator policy A1 is to wait for the reset rather than fall back to an "
             "API-credit gate. deepseek_gate is the seat that takes over",
    ),
    Gate.CI_GATE.value: GateCost(
        command="python3 scripts/review_gate_manager.py request-and-execute --gate ci_gate --pr {pr}",
        lane="gh CLI, inline (no provider)",
        usd="free",
        note="reads the checks that already ran; it does not start CI",
    ),
    Gate.WIRING_GATE.value: GateCost(
        command="python3 scripts/review_gate_manager.py request-and-execute --gate wiring_gate --pr {pr}",
        lane="local, deterministic",
        usd="free",
    ),
    Gate.CLAUDE_GITHUB_OPTIONAL.value: GateCost(
        command="python3 scripts/review_gate_manager.py request-and-execute --gate claude_github_optional --pr {pr}",
        lane="GitHub app",
        usd="subscription",
        note="optional gate: an intentional absence is a legitimate end state",
    ),
}


@dataclass(frozen=True)
class GateEvidence:
    """One review seat (or a blocking reviewer), and whether its evidence holds for THIS head."""

    gate: str
    verdict: str  # "GO" | "NO-GO" | "UNMEASURABLE"
    message: str
    record_sha: Optional[str] = None
    report_path: Optional[str] = None
    report_exists: Optional[bool] = None
    #: False when no obligation declared this gate but a result record for it
    #: exists anyway — a gate run by hand rather than through the door.
    declared: bool = True
    #: Which gate's record actually carried the evidence, when it is not the
    #: declared gate itself (OI-1576 successor / OI-1719 takeover booking), and
    #: through which route — so a satisfied gate never reads as if the declared
    #: gate looked at the code itself.
    evidence_gate: Optional[str] = None
    evidence_via: Optional[str] = None
    #: True for the line of a reviewer that rejected this head (in its JSON or in
    #: its report), as opposed to a seat without evidence: the two cost different
    #: things to close, and the renderer must not call a rejection "absent".
    rejected: bool = False

    @property
    def satisfied(self) -> bool:
        return self.verdict == "GO"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "gate": self.gate,
            "verdict": self.verdict,
            "message": self.message,
            "record_sha": self.record_sha,
            "report_path": self.report_path,
            "report_exists": self.report_exists,
            "declared": self.declared,
            "evidence_gate": self.evidence_gate,
            "evidence_via": self.evidence_via,
            "rejected": self.rejected,
        }


@dataclass
class Readiness:
    """The whole answer for one PR, renderable and serialisable."""

    pr_number: int
    facts: Dict[str, Any] = field(default_factory=dict)
    contexts: List[Any] = field(default_factory=list)
    contexts_error: Optional[str] = None
    gates: List[GateEvidence] = field(default_factory=list)
    gates_error: Optional[str] = None
    declared_gates: List[str] = field(default_factory=list)
    observed_gates: List[str] = field(default_factory=list)
    #: Gates with a request record the door wrote for this PR (``origin: "door"``, ADR-046 A6).
    #: They are not obligations, but they are not off the door either.
    door_requested_gates: List[str] = field(default_factory=list)

    @property
    def head_sha(self) -> str:
        return str(self.facts.get("headRefOid") or "")

    @property
    def unmeasurable_reasons(self) -> List[str]:
        reasons = []
        if self.contexts_error:
            reasons.append(f"required contexts: {self.contexts_error}")
        elif not self.contexts:
            # An empty required-context set is a misconfiguration, not a pass.
            # The renderer already said so; without this the verdict said READY
            # and the command exited 0 on a set nobody measured — the report
            # contradicting itself, which is the exact defect class this
            # command exists to surface on other people's evidence.
            reasons.append(
                "required contexts: branch protection lists none, so nothing was verified"
            )
        if self.gates_error:
            reasons.append(f"review gates: {self.gates_error}")
        reasons += [
            f"{c.context}: {c.detail}"
            for c in self.contexts
            if c.state == ci_contexts.STATE_UNVERIFIED
        ]
        reasons += [
            f"{g.gate}: {g.message}" for g in self.gates if g.verdict == VERDICT_UNMEASURABLE
        ]
        return reasons

    @property
    def blockers(self) -> List[str]:
        out = []
        blocking = [c for c in self.contexts if c.blocking]
        settled = [c for c in blocking if not c.transient]
        in_flight = [c for c in blocking if c.transient]
        if settled:
            out.append(f"{len(settled)} required context(s) not satisfied")
        if in_flight:
            out.append(f"{len(in_flight)} required context(s) still in flight")
        unsatisfied = [g for g in self.gates if g.verdict == "NO-GO"]
        if unsatisfied:
            out.append(f"{len(unsatisfied)} review gate(s) without evidence on this head")
        if not self.declared_gates and not self.gates_error:
            if self.observed_gates:
                out.append(
                    "no review-gate obligation declared — "
                    f"{len(self.observed_gates)} gate result(s) exist off the door"
                )
            else:
                out.append("no review-gate obligation declared for this PR")
        state = str(self.facts.get("state") or "").upper()
        if state and state != "OPEN":
            out.append(f"PR state is {state}")
        if self.facts.get("isDraft"):
            out.append("PR is a draft")
        return out

    @property
    def verdict(self) -> str:
        if self.unmeasurable_reasons:
            return VERDICT_UNMEASURABLE
        return VERDICT_NOT_READY if self.blockers else VERDICT_READY

    def costs(self) -> List[str]:
        """What it takes to close each open gap, most actionable first."""
        out = []
        never = [c for c in self.contexts if c.state == ci_contexts.STATE_NEVER_CREATED]
        no_run = [c for c in self.contexts if c.state == ci_contexts.STATE_NO_RUN]
        for group, action in ((never, "re-run"), (no_run, "start")):
            for c in group:
                out.append(
                    f"{action} {c.workflow_name or 'the producing workflow'} on {self.head_sha[:12]} "
                    f"— gh run rerun (no flags, keeps the sha) — free, for {c.context}"
                )
        failed = [c for c in self.contexts if c.state == ci_contexts.STATE_FAILED]
        for c in failed:
            out.append(f"fix and re-push — {c.context} {c.detail}")
        # The door states (ADR-061 §6) carry their own way back: a re-permit, or a new commit.
        out += [
            f"{c.context} [{c.state}] herstel: {c.recovery_for(self.pr_number)}"
            for c in self.contexts if c.recovery is not None
        ]
        if not self.declared_gates and not self.gates_error and not self.observed_gates:
            # An undeclared obligation has a cost too, and leaving it off the
            # list was the one place this report said "nothing outstanding"
            # about a PR it had just called NOT READY.
            # Subscription reviewers first (operator decision 2026-09-26): codex and
            # kimi cost nothing per run. deepseek bills API credit and is the first
            # fallback (chain codex > kimi > deepseek, OI-1984; glm left the default chain,
            # operator decision 2026-10-17).
            choices = " or ".join(
                f"{name} ({GATE_COST[name].usd})"
                for name in (Gate.CODEX_GATE.value, Gate.KIMI_GATE.value)
            )
            fallback = (
                f"{Gate.DEEPSEEK_GATE.value} ({GATE_COST[Gate.DEEPSEEK_GATE.value].usd}), "
                f"then {Gate.GLM_GATE.value} ({GATE_COST[Gate.GLM_GATE.value].usd}), only when both are unavailable"
            )
            out.append(
                f"declare and run a review gate for #{self.pr_number} — {choices}, "
                f"or {fallback}; the door writes the obligation, `vnx dispatch` is the entry"
            )
        for gate in self.gates:
            if gate.satisfied:
                continue
            cost = GATE_COST.get(gate.gate)
            if cost is None:
                out.append(
                    f"{gate.gate}: no cost entry — this gate is not in GATE_COST, so what it "
                    "takes to run is UNKNOWN, not free"
                )
                continue
            out.append(cost.describe(self.pr_number, self.head_sha))
        return out

    def to_dict(self) -> Dict[str, Any]:
        return {
            "pr_number": self.pr_number,
            "verdict": self.verdict,
            "head_sha": self.head_sha,
            "facts": self.facts,
            "contexts": [c.to_dict() for c in self.contexts],
            "contexts_error": self.contexts_error,
            "contexts_summary": ci_contexts.summarise(self.contexts) if self.contexts else None,
            "declared_gates": self.declared_gates,
            "observed_gates": self.observed_gates,
            "door_requested_gates": self.door_requested_gates,
            "gates": [g.to_dict() for g in self.gates],
            "gates_error": self.gates_error,
            "blockers": self.blockers,
            "unmeasurable": self.unmeasurable_reasons,
            "costs": self.costs(),
        }


class PRReadinessError(RuntimeError):
    """The PR itself could not be read — nothing downstream is meaningful."""


def fetch_pr_facts(pr_number: int, project_root: Path, timeout: int = 20) -> Dict[str, Any]:
    """``gh pr view`` for the fields the report needs, or raise."""
    try:
        proc = forge.change(pr_number, _PR_FIELDS, cwd=str(project_root), timeout=timeout)
    except FileNotFoundError as exc:
        raise PRReadinessError(f"gh CLI not available: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise PRReadinessError(f"gh pr view #{pr_number} timed out after {timeout}s") from exc
    if proc.returncode != 0:
        raise PRReadinessError(
            f"gh pr view #{pr_number} failed (rc={proc.returncode}): "
            f"{(proc.stderr or '').strip()[:300]}"
        )
    try:
        facts = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise PRReadinessError(f"gh pr view #{pr_number} returned unparseable JSON: {exc}") from exc
    if not isinstance(facts, dict) or not facts.get("headRefOid"):
        raise PRReadinessError(f"gh pr view #{pr_number} returned no head sha — cannot bind evidence")
    return facts


def observed_gates_for_pr(results_dir: Path, pr_number: int) -> List[str]:
    """Gates that produced a result record for this PR, declared or not.

    The obligation store is the door's record of what a PR OWES. It is empty
    for a PR whose gate was run by hand rather than dispatched through the
    door — measured on this fleet, #1701 merged with no obligation at all.
    Reading only the obligations therefore misses gate evidence that is
    sitting on disk, and reports "no gate verdict" about a PR that has one.

    Offline ``test_run`` records are excluded here for the same reason
    ``closure_verifier`` excludes them: a synthetic pr_id must never align
    with a real PR. The marker is read with the predicate the closure
    verifier reads it with (``gate_status.is_test_run_record``, OI-2113), so
    ``"TRUE"`` or ``" true "`` is a test run here too.

    An unreadable or malformed result file is skipped rather than raised on:
    unlike an obligation, a result file is not a claim that something is
    owed, so a corrupt one cannot hide an obligation. The declared list —
    which CAN hide one — still fails loud.
    """
    from gate_status import is_test_run_record

    gates: List[str] = []
    if not results_dir.is_dir():
        return gates
    for path in sorted(results_dir.glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(record, dict):
            continue
        if str(record.get("pr_id") or "") != str(pr_number):
            continue
        if is_test_run_record(record):
            continue
        gate = (record.get("gate") or "").strip()
        if gate and gate not in gates:
            gates.append(gate)
    return gates


def _request_names_pr(record: Dict[str, Any], pr_number: int) -> bool:
    """True when the request names this PR by ``pr_number`` or by a ``pr_id`` that normalises to it."""
    from gate_obligations import normalise_pr_id

    number = record.get("pr_number")
    if isinstance(number, int) and not isinstance(number, bool) and number == pr_number:
        return True
    pr_id = record.get("pr_id")
    return isinstance(pr_id, str) and bool(pr_id.strip()) and normalise_pr_id(pr_id) == str(pr_number)


def door_requested_gates_for_pr(requests_dir: Path, pr_number: int) -> List[str]:
    """Gates the door itself asked for on this PR: request records with ``origin == "door"``.

    The obligation store holds one obligation per dispatch, the primary seat. A second seat of
    the same stack is requested and run by the door too, and leaves only a request record. That
    record counts as the door's on positive evidence only (``request_is_from_the_door``): a
    record with no ``origin``, another value, unreadable JSON or no gate name is skipped, so the
    gate keeps its ``[off the door`` label. Offline ``test_run`` records never count.
    """
    from gate_status import is_test_run_record, request_is_from_the_door

    gates: List[str] = []
    if not requests_dir.is_dir():
        return gates
    for path in sorted(requests_dir.glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not request_is_from_the_door(record) or is_test_run_record(record):
            continue
        # A record that does not name this PR exactly is another PR's (or nobody's).
        if not _request_names_pr(record, pr_number):
            continue
        gate = record.get("gate")
        if isinstance(gate, str) and gate.strip() and gate.strip() not in gates:
            gates.append(gate.strip())
    return gates


def collect_gate_evidence(
    pr_number: int,
    declared_gates: Sequence[str],
    state_dir: Path,
    *,
    branch: str,
    head_sha: str,
    declared: Optional[Sequence[str]] = None,
    checkout: Optional[Path] = None,
    base_branch: Optional[str] = None,
) -> List[GateEvidence]:
    """One entry per required review seat, judged against ``head_sha``.

    Delegates to ``review_seat_evaluation.evaluate_review_seats``, the seat
    evaluation the merge door itself runs (OI-2058, R5b), so "ready" and "the
    door says GO" cannot differ: every seat filled by a distinct reviewer, and
    no review peer that rejected the head (in its JSON or in its report). Every
    rejecting reviewer gets a NO-GO entry of its own, also when its gate name
    is a seat that another reviewer filled; only a seat line that already names
    the same reviewer as NO-GO is not repeated. ``declared_gates`` (the
    obligations plus gates run off the door) decides no seat; ``declared`` marks which
    seat the door declared: an obligation, or a request record it wrote (``origin: "door"``). The required seats follow the risk class of
    the head as the door reads it (R3b), in ``checkout`` (``None``: the store's
    own checkout) against ``base_branch``, the PR's ``baseRefName`` (``None``:
    not known, so the class is high).

    On top of that it records WHERE the newest record for a seat sits when it
    is not on this head, because "the gate ran, two commits ago" and "the gate
    never ran" cost completely different things to fix and the merge door's
    binary verdict cannot tell them apart.
    """
    from review_seat_evaluation import evaluate_review_seats

    results_dir = Path(state_dir) / "review_gates" / "results"
    declared_set = set(declared_gates if declared is None else declared)
    try:
        evaluation = evaluate_review_seats(
            str(pr_number), results_dir, branch=branch, head_sha=head_sha, checkout=checkout,
            base_branch=base_branch,
        )
    except (OSError, ValueError) as exc:
        return [GateEvidence(
            gate="review_seats", verdict=VERDICT_UNMEASURABLE,
            message=f"gate evidence could not be read: {type(exc).__name__}: {exc}",
        )]
    if evaluation.required.error:
        return [GateEvidence(gate="review_seats", verdict=VERDICT_UNMEASURABLE, message=evaluation.message())]
    evidence = [
        _seat_evidence(fill, pr_number, results_dir, declared=fill.seat in declared_set,
                       hint="" if fill.filled else evaluation.hints.get(fill.seat, ""))
        for fill in evaluation.fills
    ]
    refused_seats = {line.gate for line in evidence if line.verdict == "NO-GO"}
    for rejection in evaluation.blocking:
        if rejection.gate == rejection.seat and rejection.gate in refused_seats:
            # The seat's own line already names this reviewer as NO-GO.
            continue
        evidence.append(GateEvidence(
            gate=rejection.gate, verdict="NO-GO", declared=rejection.gate in declared_set,
            message=rejection.text(), rejected=True,
        ))
    return evidence


def _seat_evidence(fill: Any, pr_number: int, results_dir: Path, *, declared: bool, hint: str = "") -> GateEvidence:
    """The readiness line for one seat, with where its newest record sits.

    A filled seat reports the record the door's route accepted
    (``SeatFill.record``, OI-2058 R5b round 3), the one track closure checks and
    ``vnx-gate/review`` proves. An open seat reports the seat gate's newest
    record on any head, so the line can say where it ran.
    """
    from closure_verifier import _find_gate_result

    anywhere = fill.record if fill.filled else _find_gate_result(fill.seat, str(pr_number), results_dir)
    record_sha = report_path = report_exists = None
    if anywhere:
        record_sha = anywhere.get("commit_sha") or None
        report_path = anywhere.get("report_path") or None
        if report_path:
            report_exists = Path(report_path).exists()
    return GateEvidence(
        gate=fill.seat,
        verdict="GO" if fill.filled else "NO-GO",
        message=f"{fill.message} — {hint}" if hint else fill.message,
        record_sha=record_sha,
        report_path=report_path,
        report_exists=report_exists,
        declared=declared,
        evidence_gate=fill.reviewer if fill.filled and fill.reviewer != fill.seat else None,
        evidence_via=fill.evidence_via or None,
    )


def assess(
    pr_number: int,
    project_root: Path,
    state_dir: Path,
    *,
    protected_branch: str = "main",
    timeout: int = 20,
) -> Readiness:
    """Build the full readiness answer for one PR.

    Raises :class:`PRReadinessError` only when the PR itself is unreadable —
    without a head sha there is nothing to bind evidence to. Every other
    failure is captured into the report as an unmeasurable section, because a
    report that dies on one unreadable input tells the reader less than one
    that says exactly which part it could not see.
    """
    facts = fetch_pr_facts(pr_number, project_root, timeout)
    report = Readiness(pr_number=pr_number, facts=facts)
    head_sha = str(facts.get("headRefOid") or "")
    branch = str(facts.get("headRefName") or "")

    try:
        report.contexts = ci_contexts.evaluate_commit(
            project_root, head_sha, branch=protected_branch, timeout=timeout,
        )
    except ci_contexts.CIContextsError as exc:
        report.contexts_error = str(exc)

    try:
        from gate_obligations import declared_gates_for_pr

        report.declared_gates = list(dict.fromkeys(declared_gates_for_pr(state_dir, pr_number)))
    except (ValueError, OSError) as exc:
        report.gates_error = f"{type(exc).__name__}: {exc}"
        return report

    results_dir = Path(state_dir) / "review_gates" / "results"
    observed = observed_gates_for_pr(results_dir, pr_number)
    report.observed_gates = [g for g in observed if g not in report.declared_gates]
    report.door_requested_gates = door_requested_gates_for_pr(
        Path(state_dir) / "review_gates" / "requests", pr_number,
    )
    report.gates = collect_gate_evidence(
        pr_number,
        report.declared_gates + report.observed_gates,
        state_dir,
        branch=branch,
        head_sha=head_sha,
        declared=report.declared_gates + report.door_requested_gates,
        checkout=project_root,
        base_branch=facts.get("baseRefName"),
    )
    return report
