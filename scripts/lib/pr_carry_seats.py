"""Steps 2 and 3 of the pr-carry chain (ADR-127): ask the required seats, then read their warnings.

The seat answer is ``evaluate_review_seats``'s alone; the exit code and JSON of the asked child decide nothing."""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import gate_run_guard
import pr_carry
from dispatch_start import pid_verdict, probe_process_started_at
from process_tree_load import build_tree, parse_ps
from secret_patterns import mask

MANAGER = Path(__file__).resolve().parents[1] / "review_gate_manager.py"
_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_TEXT_KEYS = ("message", "summary", "description", "title")
_GRACE_S = 5.0


def _results_dir(state_dir: Path) -> Path:
    return state_dir / "review_gates" / "results"


def _stop(code: str, **detail: Any) -> pr_carry.Outcome:
    return pr_carry.Outcome(False, code, None, detail or None)


def _code_of(value: Any, fallback: str) -> str:
    return value if isinstance(value, str) and _CODE.fullmatch(value) else fallback


def _read_pr(ctx: pr_carry.Context) -> Tuple[Optional[pr_carry.Outcome], Optional[str]]:
    """``(stop, base branch)``: a stop unless the open PR is still on the pinned head."""
    command = ["gh", "pr", "view", str(ctx.state["pr"]), "--json", "headRefOid,state,baseRefName"]
    try:
        done = subprocess.run(command, cwd=str(ctx.root), capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=20)
        if done.returncode != 0:
            pr_carry.say("head_unknown", done.stderr)
            return _stop("head_unknown"), None
        body = json.loads(done.stdout)
        head, state, base = body["headRefOid"], body["state"], body.get("baseRefName")
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as exc:
        pr_carry.say("head_unknown", type(exc).__name__)
        return _stop("head_unknown"), None
    if state in ("MERGED", "CLOSED"):
        return _stop("pr_closed"), None
    if state != "OPEN" or not (isinstance(head, str) and pr_carry._SHA.fullmatch(head)):
        return _stop("head_unknown"), None
    if head != ctx.state["head"]:
        return _stop("head_moved"), None
    return None, base  # a base that is no branch name makes the evaluation's risk class high


def _evaluate(ctx: pr_carry.Context, base: Optional[str]) -> Any:
    """The seat answer for the pinned head, asked the way the forge publisher asks it."""
    from review_seat_evaluation import RISK_SEAT_RULE, active_seat_rule, evaluate_review_seats

    rule = active_seat_rule()
    kwargs = {"rule": rule.rule, "rule_value": rule.value} if rule.rule != RISK_SEAT_RULE or rule.value else {}
    return evaluate_review_seats(
        str(ctx.state["pr"]), _results_dir(ctx.state_dir), branch=f"dispatch/{ctx.state['dispatch_id']}",
        head_sha=ctx.state["head"], checkout=ctx.root, base_branch=base, **kwargs)


def findings_on_head(state_dir: Path, state: Dict[str, Any], seats: Tuple[str, ...] = ()) -> List[Dict[str, str]]:
    """What every review record on the pinned head says beyond "fine", masked, for the terminal and the log."""
    from review_seat_evaluation import SeatScope, records_on_head, reviewer_gates

    results, pr = _results_dir(state_dir), str(state["pr"])
    scope = SeatScope(pr, results, f"dispatch/{state['dispatch_id']}", None, state["head"])
    gates = reviewer_gates(seats)
    found: List[Dict[str, str]] = []
    for gate in gates:  # the repository's reader skips a corrupt file; here it is a finding
        for path in (results / f"pr-{pr}-{gate}.json", results / f"pr{pr}-{gate}-contract.json"):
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
    counts: Dict[str, int] = {}
    for row in found:
        counts[row["kind"]] = counts.get(row["kind"], 0) + 1
    return counts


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


def step_seats(ctx: pr_carry.Context) -> pr_carry.Outcome:
    stop = _await_open_ask(ctx)
    if stop:
        return stop
    number = 0
    while True:
        stop, base = _read_pr(ctx)
        if stop:
            return stop
        evaluation = _evaluate(ctx, base)
        answer = _seat_answer(ctx, evaluation)
        if answer:
            return answer
        asked = (ctx.state["ask"] or {}).get("asked", [])
        judged = [f for f in evaluation.unfilled if f.spoke or f.seat in asked]
        number += 1
        if judged or not evaluation.unfilled or number > len(evaluation.required.stack):
            return _unavailable(ctx, judged or list(evaluation.unfilled))
        stop = _ask(ctx, list(evaluation.seats), number)
        if stop:
            return stop


def _unavailable(ctx: pr_carry.Context, fills: List[Any]) -> pr_carry.Outcome:
    record = (fills[0].record if fills else None) or {}
    fallback = (ctx.state["ask"] or {}).get("reason") or "no_counted_verdict"
    reason = _code_of(record.get("reason"), fallback)
    pr_carry.say("seat_unavailable", f"{', '.join(f.seat for f in fills)}: {reason}")
    return _stop("seat_unavailable", gates=[f.seat for f in fills], reason=reason)


def _await_open_ask(ctx: pr_carry.Context) -> Optional[pr_carry.Outcome]:
    """An ask that lost its chain is never repeated: wait for its verdict or for its run to end."""
    from review_seat_evaluation import reviewer_gates

    ask = ctx.state["ask"]
    if not ask or not ask["open"]:
        return None
    deadline, last_look = time.monotonic() + ctx.seat_limit_s, False
    while True:
        stop, base = _read_pr(ctx)
        if stop:
            return stop
        evaluation = _evaluate(ctx, base)
        pending = [f for f in evaluation.unfilled if f.seat in ask["asked"] and not f.spoke]
        if evaluation.go or evaluation.blocking or evaluation.required.error or not pending:
            ctx.update(ask={**ask, "open": False})
            return None
        # None (a holder that cannot be read) counts as running: unknown is never dead.
        running = any(gate_run_guard.holder_alive(ctx.state_dir, pr_ref=ctx.state["pr"], gate=gate,
                                                  head_sha=ctx.state["head"]) is not False
                      for gate in reviewer_gates(ask["asked"]))
        if not running and last_look:
            return _stop("review_outcome_unknown")
        last_look = not running  # the run may have written its verdict just after the evaluation
        if time.monotonic() >= deadline:
            return _stop("timed_out")
        if running:
            ctx.progress()
            time.sleep(0.2)


@contextlib.contextmanager
def _review_lock(ctx: pr_carry.Context):
    """One review at a time per project. The kernel frees the lock of a chain that dies."""
    fd = os.open(ctx.state_dir / "pr_carry" / "review.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:  # held, so its holder lives: waiting behind it is progress
                ctx.progress()
                time.sleep(0.2)
        yield
    finally:
        os.close(fd)


def _ask(ctx: pr_carry.Context, seats: List[str], number: int) -> Optional[pr_carry.Outcome]:
    """One ``request-and-execute`` for every required seat. A stop, or None to evaluate again."""
    with _review_lock(ctx):
        stop, _base = _read_pr(ctx)
        if stop:
            return stop
        before = ctx.state["ask"]
        asked = sorted(set((before or {}).get("asked", [])) | set(seats))
        ask = {"seats": seats, "asked": asked, "head": ctx.state["head"], "at": time.time(), "open": True,
               "reason": None}
        ctx.update(ask=ask)
        if not pr_carry.record_step(ctx, "seats", "asking", mark=f"ask{number}"):
            ctx.update(ask=before)  # nothing was asked
            return _stop("ledger_unwritable")
        command = [sys.executable, str(ctx.manager), "request-and-execute", "--review-stack", ",".join(seats),
                   "--pr", str(ctx.state["pr"]), "--branch", f"dispatch/{ctx.state['dispatch_id']}",
                   "--dispatch-id", ctx.state["dispatch_id"], "--json"]
        ended, reason = _run_child(ctx, command)
        ctx.update(ask={**ask, "open": False, "reason": reason})
        return None if ended else _stop("timed_out")


def _run_child(ctx: pr_carry.Context, command: List[str]) -> Tuple[bool, Optional[str]]:
    """``(ended in time, reason code)``. The output goes to unlinked files, so only its masked form is kept."""
    deadline = time.monotonic() + ctx.seat_limit_s
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        child = subprocess.Popen(command, cwd=str(ctx.root), stdin=subprocess.DEVNULL, stdout=out, stderr=err)
        ended = True
        while child.poll() is None:
            if time.monotonic() >= deadline:
                _end_tree(child)
                ended = False
                break
            ctx.progress()
            time.sleep(0.2)
        texts = []
        for stream in (out, err):
            stream.seek(0)
            texts.append(stream.read().decode("utf-8", errors="replace"))
    for text in texts:
        print(mask(text)[-4000:], file=sys.stderr, flush=True)
    try:
        gates = json.loads(texts[0])["gates"]
        reason = next((_code_of(g.get("reason"), "") for g in gates if g.get("reason")), "")
    except (ValueError, KeyError, TypeError, AttributeError):
        return ended, None  # only ever a hint for a stop; the verdict is the evaluation's
    return ended, reason or None


def _descendants(root_pid: int) -> List[Tuple[int, str]]:
    """``(pid, start time)`` of everything below ``root_pid``; empty, and said, when it cannot be listed."""
    try:
        done = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,pgid=,pcpu=,rss=,command="], capture_output=True,
                              text=True, errors="replace", timeout=10)
        if done.returncode != 0:
            raise OSError("ps failed")
    except (OSError, subprocess.TimeoutExpired) as exc:
        pr_carry.say("tree_unreadable", f"only the child itself can be ended: {exc}")
        return []
    found = []
    for proc in build_tree(parse_ps(done.stdout), root_pid):
        started = probe_process_started_at(proc["pid"])[1]
        if started:
            found.append((proc["pid"], started))
    return found


def _end_tree(child: subprocess.Popen) -> None:
    """Ask the child and everything below it to stop, then force it; only that tree, checked by start time."""
    tree = _descendants(child.pid)  # before the first signal: an orphan leaves the tree
    for number in (signal.SIGTERM, signal.SIGKILL):
        for pid, started in tree:
            if pid_verdict(pid, started) is True:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, number)
        child.send_signal(number)
        end = time.monotonic() + _GRACE_S
        while time.monotonic() < end and (child.poll() is None or any(
                pid_verdict(pid, started) is True for pid, started in tree)):
            time.sleep(0.1)
    child.wait()


def step_warnings(ctx: pr_carry.Context) -> pr_carry.Outcome:
    stop, base = _read_pr(ctx)
    if stop:
        return stop
    seats = _evaluate(ctx, base).seats
    found = findings_on_head(ctx.state_dir, ctx.state, seats)
    if found:
        code = "rejected" if any(row["kind"] == "blocking" for row in found) else "needs_reading"
        _say_findings(code, found)
        return _stop(code, gates=sorted({row["gate"] for row in found}), counts=_counted(found))
    stop, _base = _read_pr(ctx)  # once more, right before ``ready``
    return stop or pr_carry.Outcome(True, "passed")
