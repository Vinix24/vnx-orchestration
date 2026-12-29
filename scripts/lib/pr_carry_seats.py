"""Steps 2 and 3 of the pr-carry chain (ADR-128): wait for the verdicts of the required seats, then read their warnings.

The seat answer is ``evaluate_review_seats``'s alone. A seat nobody asked is asked here, once per head, through
``review_gate_manager.py``; the exit code and the output of that run decide nothing."""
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
from collections import Counter
from pathlib import Path
from typing import Any, Collection, Dict, Iterator, List, Optional, Set, Tuple

import gate_run_guard
import pr_carry
from blast_radius import _round_base
from dispatch_start import LEDGER_FILENAME, pid_verdict, probe_process_started_at
from ndjson_io import read_ndjson_strict_bytes
from process_tree_load import build_tree, parse_ps
from secret_patterns import mask

MANAGER = Path(__file__).resolve().parents[1] / "review_gate_manager.py"
FILES_EVERY_S = 5.0  # a look at the record files, on this disk
HEAD_EVERY_S = 30.0  # a read of the head at GitHub
HEAD_READS, HEAD_AGAIN_S = 3, 5.0  # before a head is unknown (OI-3786)
_GRACE_S = 5.0  # between asking a run to stop and forcing it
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
    """``(stop, base branch)``: a stop unless the open PR is still on the pinned head.

    Only ``head_unknown`` is read again; a moved head and a closed PR are answers."""
    for _again in range(HEAD_READS - 1):
        stop, base = _read_pr_once(ctx)
        if not stop or stop.code != "head_unknown":
            return stop, base
        time.sleep(HEAD_AGAIN_S)
    return _read_pr_once(ctx)


def _read_pr_once(ctx: pr_carry.Context) -> Tuple[Optional[pr_carry.Outcome], Optional[str]]:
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


def _scope(state_dir: Path, state: Dict[str, Any]) -> Any:
    from review_seat_evaluation import SeatScope

    return SeatScope(str(state["pr"]), _results_dir(state_dir), _scope_branch(state), None, state["head"])


def findings_on_head(state_dir: Path, state: Dict[str, Any], seats: Tuple[str, ...] = ()) -> List[Dict[str, str]]:
    """What every review record on the pinned head says beyond "fine", masked, for the terminal and the log."""
    from review_seat_evaluation import records_on_head, reviewer_gates

    results, pr = _results_dir(state_dir), str(state["pr"])
    scope = _scope(state_dir, state)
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


def _unavailable(fills: List[Any], said: Optional[str] = None) -> pr_carry.Outcome:
    record = (fills[0].record if fills else None) or {}
    reason = _code_of(record.get("reason"), said or "no_counted_verdict")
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


def _ended(fill: Any) -> bool:
    """Its record says that a run ended without a verdict that counts. A seat that is not ended is silent."""
    from gate_status import INCOMPLETE_STATES, canonical_status

    return fill.spoke or (fill.record is not None and canonical_status(fill.record) not in INCOMPLETE_STATES)


def _claims(ctx: pr_carry.Context) -> Optional[Set[str]]:
    """The seats this project asked on this PR and head, by the ledger and the state; None when unreadable.

    Only a confirmed line starts a run, so a torn end of the ledger holds no claim (the reader skips it)."""
    asked = set((ctx.state["ask"] or {}).get("seats", ()))  # no ``ask`` in the state: the ledger decides
    ledger = ctx.state_dir / LEDGER_FILENAME
    try:
        with open(ledger, "rb") as lines:
            for line in lines:
                if b"pr_carry_step" in line:  # the ledger is over 230 MB: nothing else is parsed
                    for row in read_ndjson_strict_bytes(line, source=ledger):
                        asked.update(_claimed_seats(row, ctx.state))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
        pr_carry.say("ledger_unreadable", f"{type(exc).__name__}: {exc}")
        return None
    return asked


def _claimed_seats(row: Dict[str, Any], state: Dict[str, Any]) -> List[str]:
    """The seats of one claim on this head; raises on a claim that does not say what it is about."""
    if row.get("event_type") != "pr_carry_step" or (row["step"], row["code"]) != ("seats", "asking"):
        return []
    about, seats = (row["project_id"], row["pr_number"], row["commit_sha"]), row["seats"]
    if [type(part) for part in about] != [str, int, str]:
        raise ValueError("a claim without a project, PR or head")
    if about != (state["project_id"], state["pr"], state["head"]):
        return []
    if not isinstance(seats, list) or not seats or not all(isinstance(seat, str) for seat in seats):
        raise ValueError("a claim without seats")
    return seats


def _idle(ctx: pr_carry.Context, evaluation: Any, asked: Collection[str]) -> List[Any]:
    """The unfilled seats without a living run. A holder that cannot be read counts as living."""
    from review_seat_evaluation import reviewer_gates, stated_seats_on_head

    gates = reviewer_gates(evaluation.seats)
    stated = stated_seats_on_head(_scope(ctx.state_dir, ctx.state), gates)  # another reader may fill the seat
    living = {stated.get(gate, gate) for gate in gates if gate_run_guard.holder_alive(
        ctx.state_dir, pr_ref=ctx.state["pr"], gate=gate, head_sha=ctx.state["head"]) is not False}
    if _own_ask_runs(ctx):  # it holds no run lock before its first reviewer and between two of them
        living.update(asked)
    return [fill for fill in evaluation.unfilled if fill.seat not in living]


def _review_lock_path(ctx: pr_carry.Context) -> Path:
    return ctx.state_dir / "pr_carry" / "review.lock"


def _stamp(ctx: pr_carry.Context) -> bytes:
    return f"{ctx.state['pr']} {ctx.state['head']}".encode()


def _own_ask_runs(ctx: pr_carry.Context) -> bool:
    """Is the review lock held for this PR and head? Another chain that finds it busy meanwhile looks again later."""
    try:
        fd = os.open(_review_lock_path(ctx), os.O_RDONLY)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return os.pread(fd, 100, 0) in (b"", _stamp(ctx))  # empty: taken and not signed yet, so unknown
    finally:
        os.close(fd)


@contextlib.contextmanager
def _review_lock(ctx: pr_carry.Context) -> Iterator[Optional[int]]:
    """The one review place of the project, or None while another run holds it. The run that is started inherits
    the descriptor, so the place stays taken when the chain dies and is free when both are gone."""
    fd: Optional[int] = os.open(_review_lock_path(ctx), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            fd = None
        else:
            os.ftruncate(fd, 0)
            os.pwrite(fd, _stamp(ctx), 0)
        yield fd
    finally:
        if fd is not None:
            os.close(fd)


def _ask(ctx: pr_carry.Context, asked: Set[str]) -> Tuple[Optional[pr_carry.Outcome], List[str], Optional[str]]:
    """``(stop, seats asked, reason the run named)``: one run for every silent seat that nobody asked. No seats:
    the review place is taken, or somebody else was first."""
    with _review_lock(ctx) as held:
        if held is None:
            return None, [], None
        stop, base = _read_pr(ctx)
        if stop:
            return stop, [], None
        evaluation = _evaluate(ctx, base)
        if evaluation.required.error or evaluation.blocking:
            return None, [], None
        seats = [f.seat for f in _idle(ctx, evaluation, asked) if f.seat not in asked and not _ended(f)]
        if not seats:
            return None, [], None
        if not pr_carry.record_step(ctx, "seats", "asking", mark="ask-" + "-".join(seats), detail={"seats": seats}):
            return _stop("ledger_unwritable"), [], None
        ctx.update(ask={"head": ctx.state["head"], "seats": sorted(asked.union(seats)), "at": time.time()})
        ended, reason = _run_child(ctx, [
            sys.executable, str(ctx.manager or MANAGER), "request-and-execute", "--review-stack", ",".join(seats),
            "--pr", str(ctx.state["pr"]), "--branch", _scope_branch(ctx.state),
            "--dispatch-id", ctx.state["dispatch_id"], "--json"], held)
        return (None if ended else _stop("timed_out", gates=seats)), seats, reason


def _run_child(ctx: pr_carry.Context, command: List[str], held: int) -> Tuple[bool, Optional[str]]:
    """``(ended in time, reason code)``. The output goes to unlinked files, so only its masked form is kept."""
    deadline = time.monotonic() + ctx.seat_limit_s
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        child = subprocess.Popen(command, cwd=str(ctx.root), stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                 pass_fds=(held,))
        while child.poll() is None and time.monotonic() < deadline:
            ctx.progress()
            with contextlib.suppress(subprocess.TimeoutExpired):  # not ended yet: the loop looks again
                child.wait(timeout=min(FILES_EVERY_S, max(deadline - time.monotonic(), 0.01)))
        ended = child.poll() is not None
        if not ended:
            _end_tree(child)
        texts = []
        for stream in (out, err):
            stream.seek(0)
            texts.append(stream.read().decode("utf-8", errors="replace"))
    for text in texts:
        print(mask(text)[-4000:], file=sys.stderr, flush=True)
    try:
        named = [_code_of(gate.get("reason"), "") for gate in json.loads(texts[0])["gates"]]
    except (ValueError, KeyError, TypeError, AttributeError):
        named = []  # only ever a hint for a stop; the verdict is the evaluation's
    return ended, next(filter(None, named), None)


def _descendants(root_pid: int) -> Dict[int, str]:
    """``{pid: start time}`` of everything below ``root_pid``; empty, and said, when it cannot be listed."""
    try:
        done = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,pgid=,pcpu=,rss=,command="], capture_output=True,
                              text=True, errors="replace", timeout=10)
        if done.returncode != 0:
            raise OSError("ps failed")
    except (OSError, subprocess.TimeoutExpired) as exc:
        pr_carry.say("tree_unreadable", f"only the child itself can be ended: {exc}")
        return {}
    pids = [proc["pid"] for proc in build_tree(parse_ps(done.stdout), root_pid)]
    return {pid: started for pid in pids if (started := probe_process_started_at(pid)[1])}


def _end_tree(child: subprocess.Popen) -> None:
    """Ask the child and everything below it to stop, then force it; only that tree, checked by start time."""
    tree: Dict[int, str] = {}
    for number in (signal.SIGTERM, signal.SIGKILL):
        if child.poll() is None:  # before the signal: an orphan leaves the tree
            tree.update(_descendants(child.pid))
        child.send_signal(number)  # first, so it starts no next reviewer
        for pid, started in tree.items():
            if pid_verdict(pid, started) is True:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, number)
        end = time.monotonic() + _GRACE_S
        while time.monotonic() < end and (child.poll() is None or any(
                pid_verdict(pid, started) is True for pid, started in tree.items())):
            time.sleep(0.1)
    child.wait()


def _without_a_verdict(fills: List[Any], reason: Optional[str]) -> pr_carry.Outcome:
    ended = [fill for fill in fills if _ended(fill)]
    if ended:
        return _unavailable(ended, reason)
    return _stop("review_outcome_unknown", gates=[f.seat for f in fills], **({"reason": reason} if reason else {}))


def step_seats(ctx: pr_carry.Context) -> pr_carry.Outcome:
    """Wait for the verdicts, and ask the silent seats that nobody asked. An evaluation fetches the PR from GitHub
    (its risk class), so between two reads of the head it runs only when a record changed or a run is gone."""
    deadline, asked, gone, reason = time.monotonic() + ctx.seat_limit_s, None, set(), None
    stop, base = _read_pr(ctx)
    read_at, seen = time.monotonic(), None
    while not stop:
        now = _records_seen(ctx)
        if now != seen:
            seen, evaluation = now, _evaluate(ctx, base)
            answer = _seat_answer(ctx, evaluation)
            if answer:
                return (_read_pr(ctx)[0] or answer) if answer.go_on else answer
        if asked is None:
            asked = set() if ctx.wait_only else _claims(ctx)
            if asked is None:
                return _stop("ledger_unreadable")
        idle = _idle(ctx, evaluation, asked)
        over = [fill for fill in idle if fill.seat in asked or _ended(fill)]
        if any(fill.seat in gone for fill in over):
            return _without_a_verdict([fill for fill in over if fill.seat in gone], reason)
        gone = {fill.seat for fill in over}
        if gone:  # the run may have written its verdict just after the evaluation: once more
            seen = None
            continue
        if idle and not ctx.wait_only:
            stop, seats, named = _ask(ctx, asked)
            if stop:
                return stop
            if seats:  # the run had its own limit, so the wait after it starts again
                asked, reason, deadline = asked.union(seats), named, time.monotonic() + ctx.seat_limit_s
                stop, base = _read_pr(ctx)
                read_at, seen = time.monotonic(), None
                continue
        left = deadline - time.monotonic()
        if left <= 0:
            return _stop("timed_out", gates=[fill.seat for fill in evaluation.unfilled])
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
    answer = _seat_answer(ctx, evaluation) or _unavailable(list(evaluation.unfilled))
    if not answer.go_on:
        return answer
    found = findings_on_head(ctx.state_dir, ctx.state, evaluation.seats)
    if found:
        code = "rejected" if any(row["kind"] == "blocking" for row in found) else "needs_reading"
        _say_findings(code, found)
        return _stop(code, gates=sorted({row["gate"] for row in found}), counts=_counted(found))
    stop, _base = _read_pr(ctx)  # once more, right before ``ready``
    return stop or pr_carry.Outcome(True, "passed")
