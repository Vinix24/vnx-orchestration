"""Steps 2 and 3 of the pr-carry chain (ADR-128): wait for the verdicts of the required seats, then read their warnings.

The seat answer is ``evaluate_review_seats``'s alone. The chain asks nobody for a review."""
from __future__ import annotations

import contextlib
import json
import re
import subprocess
import time
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pr_carry
from blast_radius import _round_base
from secret_patterns import mask

FILES_EVERY_S = 5.0  # a look at the record files, on this disk
HEAD_EVERY_S = 30.0  # a read of the head at GitHub
_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_TEXT_KEYS = ("message", "summary", "description", "title")


def _results_dir(state_dir: Path) -> Path:
    return state_dir / "review_gates" / "results"


def _stop(code: str, **detail: Any) -> pr_carry.Outcome:
    return pr_carry.Outcome(False, code, None, detail or None)


def _code_of(value: Any, fallback: str) -> str:
    return value if isinstance(value, str) and _CODE.fullmatch(value) else fallback


def branches_of(dispatch_id: str) -> Tuple[str, str]:
    """The branches a PR of this dispatch may be on: its own, or the one of the first round it pushes to."""
    return f"dispatch/{dispatch_id}", f"dispatch/{_round_base(dispatch_id)}"


def _scope_branch(state: Dict[str, Any]) -> str:
    """The branch the records name. A state without one is of a chain that accepted the exact branch only."""
    return state.get("branch") or f"dispatch/{state['dispatch_id']}"


def _read_pr(ctx: pr_carry.Context) -> Tuple[Optional[pr_carry.Outcome], Optional[str]]:
    """``(stop, base branch)``: a stop unless the open PR is still on the pinned head."""
    command = ["gh", "pr", "view", str(ctx.state["pr"]), "--json", "headRefOid,headRefName,state,baseRefName"]
    try:
        done = subprocess.run(command, cwd=str(ctx.root), capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=20)
        if done.returncode != 0:
            pr_carry.say("head_unknown", done.stderr)
            return _stop("head_unknown"), None
        body = json.loads(done.stdout)
        head, state, base = body["headRefOid"], body["state"], body.get("baseRefName")
        branch = body["headRefName"]
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as exc:
        pr_carry.say("head_unknown", type(exc).__name__)
        return _stop("head_unknown"), None
    if state in ("MERGED", "CLOSED"):
        return _stop("pr_closed"), None
    if state != "OPEN" or not (isinstance(head, str) and pr_carry._SHA.fullmatch(head)):
        return _stop("head_unknown"), None
    if head != ctx.state["head"]:
        return _stop("head_moved"), None
    if branch not in branches_of(ctx.state["dispatch_id"]):
        return _stop("head_unknown"), None
    ctx.update(branch=branch)
    return None, base  # a base that is no branch name makes the evaluation's risk class high


def _evaluate(ctx: pr_carry.Context, base: Optional[str]) -> Any:
    """The seat answer for the pinned head, asked the way the forge publisher asks it."""
    from review_seat_evaluation import RISK_SEAT_RULE, active_seat_rule, evaluate_review_seats

    rule = active_seat_rule()
    kwargs = {"rule": rule.rule, "rule_value": rule.value} if rule.rule != RISK_SEAT_RULE or rule.value else {}
    return evaluate_review_seats(
        str(ctx.state["pr"]), _results_dir(ctx.state_dir), branch=_scope_branch(ctx.state),
        head_sha=ctx.state["head"], checkout=ctx.root, base_branch=base, **kwargs)


def findings_on_head(state_dir: Path, state: Dict[str, Any], seats: Tuple[str, ...] = ()) -> List[Dict[str, str]]:
    """What every review record on the pinned head says beyond "fine", masked, for the terminal and the log."""
    from review_seat_evaluation import SeatScope, records_on_head, reviewer_gates

    results, pr = _results_dir(state_dir), str(state["pr"])
    scope = SeatScope(pr, results, _scope_branch(state), None, state["head"])
    gates = reviewer_gates(seats)
    found: List[Dict[str, str]] = []
    for gate in gates:  # the repository's reader skips a corrupt file; here it is a finding
        for path in (results / f"pr-{pr}-{gate}.json", results / f"{pr}-{gate}-contract.json"):
            try:
                if not isinstance(json.loads(path.read_text(encoding="utf-8")), dict):
                    raise ValueError("no object")
            except FileNotFoundError:
                continue
            except (OSError, ValueError):
                found.append(_finding("unreadable", gate, "unreadable", "the result record cannot be read", path))
    for gate, entries in records_on_head(scope, {}, gates).items():
        for entry in entries:
            found.extend(_judge(gate, entry.record))
    return found


def _finding(kind: str, gate: str, severity: str, said: Any, report: Any) -> Dict[str, str]:
    return {"kind": kind, "gate": gate, "severity": " ".join(mask(severity).split())[:40],
            "text": " ".join(mask(str(said)).split())[:200], "report": mask(str(report or "no report"))}


def _judge(gate: str, record: Dict[str, Any]) -> List[Dict[str, str]]:
    """The findings of one record. Only a list that is there and empty (or all ``info``) says nothing."""
    report = record.get("report_path")
    found: List[Dict[str, str]] = []
    for name, kind in (("blocking_findings", "blocking"), ("advisory_findings", "advisory")):
        entries = record.get(name)
        if not isinstance(entries, list):
            found.append(_finding("unreadable", gate, "unreadable", f"{name} is no list", report))
            continue
        for entry in entries:
            row = entry if isinstance(entry, dict) else {}
            severity = row.get("severity") if isinstance(row.get("severity"), str) else "missing"
            if kind == "advisory" and severity == "info":
                continue
            said = next((row[k] for k in _TEXT_KEYS if row.get(k)), entry)
            found.append(_finding(kind, gate, severity, said, report))
    # The success record of a review run carries no ``required_reruns`` key at all, so an absent key is "none".
    reruns = record.get("required_reruns", [])
    if reruns != []:
        found.append(_finding("rerun", gate, "rerun", f"required_reruns: {reruns}", report))
    return found


def _counted(found: List[Dict[str, str]]) -> Dict[str, int]:
    return dict(Counter(row["kind"] for row in found))


def _say_findings(code: str, found: List[Dict[str, str]]) -> None:
    for row in found:
        pr_carry.say(code, f"{row['gate']} {row['severity']}: {row['text']}")
        pr_carry.say(code, f"report of {row['gate']}: {row['report']}")


def _seat_answer(ctx: pr_carry.Context, evaluation: Any) -> Optional[pr_carry.Outcome]:
    """The stop or pass the evaluation itself gives; None when seats are still to be judged."""
    if evaluation.required.error or not evaluation.seats:
        pr_carry.say("seats_unknown", evaluation.required.error or "no seat is required")
        return _stop("seats_unknown")
    if evaluation.blocking:
        found = findings_on_head(ctx.state_dir, ctx.state, evaluation.seats)
        _say_findings("rejected", found)
        return _stop("rejected", gates=sorted({r.gate for r in evaluation.blocking}), counts=_counted(found))
    return pr_carry.Outcome(True, "passed") if evaluation.go else None


def _unavailable(ctx: pr_carry.Context, fills: List[Any]) -> pr_carry.Outcome:
    record = (fills[0].record if fills else None) or {}
    reason = _code_of(record.get("reason"), "no_counted_verdict")
    pr_carry.say("seat_unavailable", f"{', '.join(f.seat for f in fills)}: {reason}")
    return _stop("seat_unavailable", gates=[f.seat for f in fills], reason=reason)


def _records_seen(ctx: pr_carry.Context) -> Dict[str, Tuple[int, int, int]]:
    """What tells a new or changed record of this PR from the last look. It only decides when to evaluate."""
    seen = {}
    for path in _results_dir(ctx.state_dir).glob(f"*{ctx.state['pr']}-*.json"):
        with contextlib.suppress(FileNotFoundError):  # gone since the listing: no record
            found = path.stat()
            seen[path.name] = (found.st_ino, found.st_mtime_ns, found.st_size)
    return seen


def _judge_seats(ctx: pr_carry.Context, evaluation: Any) -> Optional[pr_carry.Outcome]:
    """A stop or a pass, or None while every unfilled seat is silent."""
    from gate_status import INCOMPLETE_STATES, canonical_status

    answer = _seat_answer(ctx, evaluation)
    if answer:
        return answer
    ended = [f for f in evaluation.unfilled
             if f.spoke or (f.record is not None and canonical_status(f.record) not in INCOMPLETE_STATES)]
    return _unavailable(ctx, ended) if ended else None


def step_seats(ctx: pr_carry.Context) -> pr_carry.Outcome:
    """Wait for the verdicts. An evaluation fetches the PR from GitHub (its risk class), so between two reads of
    the head it runs only when a record changed."""
    deadline = time.monotonic() + ctx.seat_limit_s
    stop, base = _read_pr(ctx)
    read_at, seen, silent = time.monotonic(), None, []
    while not stop:
        now = _records_seen(ctx)
        if now != seen:
            seen, evaluation = now, _evaluate(ctx, base)
            answer = _judge_seats(ctx, evaluation)
            if answer:
                return (_read_pr(ctx)[0] or answer) if answer.go_on else answer
            silent = [f.seat for f in evaluation.unfilled]
        left = deadline - time.monotonic()
        if left <= 0:
            return _stop("timed_out", gates=silent)
        ctx.progress()
        time.sleep(min(FILES_EVERY_S, left))
        if time.monotonic() - read_at >= HEAD_EVERY_S:
            stop, base = _read_pr(ctx)
            read_at, seen = time.monotonic(), None
    return stop


def step_warnings(ctx: pr_carry.Context) -> pr_carry.Outcome:
    stop, base = _read_pr(ctx)
    if stop:
        return stop
    evaluation = _evaluate(ctx, base)  # again: a verdict of the step before may be gone
    answer = _seat_answer(ctx, evaluation) or _unavailable(ctx, list(evaluation.unfilled))
    if not answer.go_on:
        return answer
    found = findings_on_head(ctx.state_dir, ctx.state, evaluation.seats)
    if found:
        code = "rejected" if any(row["kind"] == "blocking" for row in found) else "needs_reading"
        _say_findings(code, found)
        return _stop(code, gates=sorted({row["gate"] for row in found}), counts=_counted(found))
    stop, _base = _read_pr(ctx)  # once more, right before ``ready``
    return stop or pr_carry.Outcome(True, "passed")
