"""After the accept a chain carries one PR by itself (ADR-127, ADR-128): the steps, the state file and the events.

The chain process is the only writer of ``<state dir>/pr_carry/<pr>.json`` and holds ``<pr>.lock`` while it
lives. Only codes, numbers and ids reach that file and the ledger; text of ``gh`` goes to the terminal or the
log, masked."""
from __future__ import annotations

import fcntl
import json
import os
import re
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Collection, Dict, NamedTuple, Optional, Tuple

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parent.parent)]

import atomic_io  # noqa: E402
import ci_cli  # noqa: E402
import ci_snapshot as cs  # noqa: E402
import forge_protection_drift as fpd  # noqa: E402
import optional_features  # noqa: E402
from dispatch_start import LEDGER_FILENAME, pid_verdict, probe_process_started_at  # noqa: E402
from merge_preflight_ci_check import _resolve_workflow_name  # noqa: E402
from secret_patterns import mask  # noqa: E402

SCHEMA = "pr_carry/1"
LIMITS = {"ci_minutes": 60.0, "seat_minutes": 45.0, "wait_minutes": 120.0, "publish_seconds": 30.0}
READY, MERGED, NO_CHAIN, UNREADABLE = "ready", "merged", "no_chain", "state_unreadable"
CI_ONLY = "ready_for_review"  # the end of a chain from before ADR-128: CI green, no review read
END_CODES = frozenset({READY, CI_ONLY, "no_ci", "ci_unknown", "ci_red", "head_moved", "pr_closed", "timed_out",
                       "ledger_unwritable", "internal_error", UNREADABLE,
                       "rejected", "needs_reading", "seat_unavailable", "seats_unknown", "head_unknown",
                       "review_outcome_unknown", "ledger_unreadable",
                       MERGED, "obligation_unregistered", "door_refused", "merge_unrecorded", "merge_unknown"})
FAILED_RUNS = frozenset({"failure", "timed_out", "startup_failure"})
DISPATCH_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_SHA = re.compile(r"[0-9a-f]{40}")
_FIELDS = ("schema", "project_id", "pr", "dispatch_id", "head", "step", "done", "pid", "started_at", "progress_at", "end",
           "ask", "detail")


class Outcome(NamedTuple):
    go_on: bool
    code: str
    run_id: Optional[int] = None
    detail: Optional[Dict[str, Any]] = None  # codes, gate names and counts only


class StateUnreadable(Exception):
    """The state file is there and is not one this module wrote for this project and PR."""


def say(code: str, text: object) -> None:
    print(f"{code}: {' '.join(mask(str(text)).split())[:200]}", file=sys.stderr, flush=True)


def state_path(state_dir: Path, pr: int) -> Path:
    return state_dir / "pr_carry" / f"{pr}.json"


def _well_formed(data: Any, project_id: str, pr: int) -> bool:
    if not isinstance(data, dict) or set(data) - {"branch"} != set(_FIELDS) or not isinstance(data.get("branch", ""), str):
        return False
    end = data["end"]
    return (data["schema"] == SCHEMA and data["project_id"] == project_id and data["pr"] == pr
            and isinstance(data["dispatch_id"], str) and bool(DISPATCH_ID.fullmatch(data["dispatch_id"]))
            and isinstance(data["head"], str) and bool(_SHA.fullmatch(data["head"]))
            and all(type(data[k]) is int and data[k] >= 0 for k in ("step", "done"))
            and type(data["pid"]) is int and data["pid"] > 0 and type(data["progress_at"]) in (int, float)
            and isinstance(data["started_at"], (str, type(None))) and isinstance(data["detail"], (dict, type(None)))
            and _ask_formed(data["ask"])
            and (end is None or isinstance(end, dict) and set(end) == {"code", "run_id"}
                 and end["code"] in END_CODES and (end["run_id"] is None or type(end["run_id"]) is int)))


def _ask_formed(ask: Any) -> bool:
    return ask is None or (
        isinstance(ask, dict) and set(ask) == {"head", "seats", "at"} and isinstance(ask["head"], str)
        and bool(_SHA.fullmatch(ask["head"])) and type(ask["at"]) in (int, float)
        and isinstance(ask["seats"], list) and all(isinstance(seat, str) for seat in ask["seats"]))


def load_state(state_dir: Path, project_id: str, pr: int) -> Optional[Dict[str, Any]]:
    """None only when there is no file; every other failure is :class:`StateUnreadable`."""
    try:
        data = json.loads(state_path(state_dir, pr).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError) as exc:
        raise StateUnreadable(type(exc).__name__) from exc
    if isinstance(data, dict):
        data.setdefault("detail", None)  # a file from before ADR-128 has no such field
        data.setdefault("ask", None)  # nor has one from before the chain asked the seats itself
    if not _well_formed(data, project_id, pr):
        raise StateUnreadable("shape")
    return data


class Context:
    """One run of the chain; every change of the state goes to disk at once."""
    def __init__(self, root: Path, state_dir: Path, state: Dict[str, Any], limit_s: float, seat_limit_s: float,
                 manager: Optional[Path] = None, wait_only: bool = False):
        self.root, self.state_dir, self.state, self.limit_s = root, state_dir, state, limit_s
        self.seat_limit_s, self.manager, self.wait_only = seat_limit_s, manager, wait_only
        self.run_token = uuid.uuid4().hex[:12]

    def update(self, **changes: Any) -> None:
        self.state.update(changes)
        atomic_io.atomic_write_json(state_path(self.state_dir, self.state["pr"]), self.state)

    def progress(self) -> None:
        self.update(progress_at=time.time())


def _ci_required(ctx: Context) -> bool:
    """The feature ``ci`` as the merge door reads it: the protection file of main plus the project settings."""
    path, fetched = fpd.fetch_project_yaml_from_ref(ctx.root, "main")
    if fetched.error or (not fetched.not_found and not isinstance(fetched.text, str)):
        raise optional_features.OptionalFeatureRefused("branch_protection_unreadable", fetched.error or "empty read")
    states = optional_features.snapshot(ctx.state["project_id"], protection_yaml=fetched.text,
                                        protection_source=f"{path}@main", project_root=ctx.root)
    on = states["ci"].on
    if type(on) is not bool:
        raise optional_features.OptionalFeatureRefused("ci_requirement_unreadable", "CI requirement is not boolean")
    return on


def _outcome_of(result: ci_cli.Result) -> Outcome:
    """Only an exit 0 with ``success`` goes on; every answer not named here is ``ci_unknown``."""
    run_id = result.run["id"] if result.run else None
    if result.exit == 0 and result.word == "success":
        return Outcome(True, "passed", run_id)
    if result.exit == 3 and result.word in FAILED_RUNS:
        return Outcome(False, "ci_red", run_id)
    if result.exit == 6 and result.word == "other_head":
        return Outcome(False, "head_moved")
    if result.exit == 6 and result.word in ("closed", "merged"):
        return Outcome(False, "pr_closed")
    if result.exit == 7 and result.word == "running":
        return Outcome(False, "timed_out", run_id)
    return Outcome(False, "ci_unknown", run_id)


def step_ci(ctx: Context) -> Outcome:
    deadline = time.monotonic() + ctx.limit_s
    try:
        if not _ci_required(ctx):
            return Outcome(False, "no_ci")
        declared, error = fpd.fetch_ci_workflow_from_main(ctx.root)
        if error:
            say("ci_unknown", error)
            return Outcome(False, "ci_unknown")
        workflow = cs.CiSnapshot(ctx.root).workflow_file(_resolve_workflow_name(None, declared), deadline)
        snap = cs.CiSnapshot(ctx.root, workflow=workflow)
    except (cs.NotKnown, optional_features.OptionalFeatureRefused) as exc:
        say("ci_unknown", getattr(exc, "said", "") or exc)
        return Outcome(False, "ci_unknown")
    result = ci_cli.wait(snap, ctx.state["pr"], ctx.state["head"], deadline - time.monotonic(),
                         on_fresh=lambda _reading: ctx.progress())
    return _outcome_of(result)


def step_seats(ctx: Context) -> Outcome:
    import pr_carry_seats  # noqa: PLC0415 -- it imports this module

    return pr_carry_seats.step_seats(ctx)


def step_warnings(ctx: Context) -> Outcome:
    import pr_carry_seats  # noqa: PLC0415

    return pr_carry_seats.step_warnings(ctx)


def step_merge(ctx: Context) -> Outcome:
    import pr_carry_merge  # noqa: PLC0415
    return pr_carry_merge.step_merge(ctx)


STEPS: Tuple[Callable[[Context], Outcome], ...] = (step_ci, step_seats, step_warnings, step_merge)


def record_step(ctx: Context, step: str, code: str, mark: str = "",
                detail: Optional[Dict[str, Any]] = None) -> bool:
    """One ``pr_carry_step`` line (ADR-005); False when it is not confirmed on disk."""
    from governance_receipts import append_receipt_payload  # noqa: PLC0415
    from append_receipt_internals.common import AppendReceiptError  # noqa: PLC0415
    state = ctx.state
    receipt = {"timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "event_type": "pr_carry_step",
               "project_id": state["project_id"], "dispatch_id": state["dispatch_id"], "pr_number": state["pr"],
               "commit_sha": state["head"], "step": step, "code": code, "source": "pr_carry",  # no "status": not an outcome
               # the ledger tells two lines of one dispatch and head apart by ``gate`` alone, so it is per run and line
               "gate": ":".join(filter(None, ("pr_carry", ctx.run_token, step, mark))), **(detail or {})}
    try:
        result = append_receipt_payload(receipt, receipts_file=str(ctx.state_dir / LEDGER_FILENAME))
    except (AppendReceiptError, OSError) as exc:
        say("ledger_unwritable", exc)
        return False
    return getattr(result, "status", None) == "appended"


def _finish(ctx: Context, code: str, run_id: Optional[int] = None, detail: Optional[Dict[str, Any]] = None) -> str:
    ctx.update(end={"code": code, "run_id": run_id}, detail=detail)
    return code


def run_chain(ctx: Context) -> str:
    """The steps that are not done for this head, in order; the event is written before the step counts."""
    for number, step in enumerate(STEPS, 1):
        if number <= ctx.state["done"]:
            continue
        ctx.update(step=number)
        outcome = step(ctx)
        if not record_step(ctx, step.__name__.removeprefix("step_"), outcome.code, detail=outcome.detail):
            return _finish(ctx, "ledger_unwritable")
        if not outcome.go_on:
            return _finish(ctx, outcome.code, outcome.run_id, outcome.detail)
        if step is step_ci:  # seats and warnings are evidence: read again at every start
            ctx.update(done=number)
    return _finish(ctx, MERGED)  # only a confirmed merge passes the last step; without one it ends itself


def chain_main(root: Path, state_dir: Path, project_id: str, pr: int, dispatch_id: str, head: str,
               limit_s: float, publish: Callable[[], None], seat_limit_s: float,
               manager: Optional[Path] = None, wait_only: bool = False) -> None:
    """The body of the chain process. ``publish`` tells ``start`` that the state of this run is on disk."""
    old = load_state(state_dir, project_id, pr)
    same = old is not None and old["head"] == head and old["dispatch_id"] == dispatch_id
    done = min(old["done"], 1) if same else 0
    pid = os.getpid()
    ctx = Context(root, state_dir, {}, limit_s, seat_limit_s, manager, wait_only)
    ask = old["ask"] if old is not None and old["ask"] and old["ask"]["head"] == head else None
    ctx.update(schema=SCHEMA, project_id=project_id, pr=pr, dispatch_id=dispatch_id, head=head, step=done,
               done=done, pid=pid, started_at=probe_process_started_at(pid)[1], progress_at=time.time(), end=None,
               ask=ask, detail=None)
    publish()
    try:
        run_chain(ctx)
    except Exception as exc:  # the chain has no caller: the end line is how a fault stays visible
        say("internal_error", f"{type(exc).__name__}: {exc}")
        _record_fault(ctx)
        _finish(ctx, "internal_error")


def _record_fault(ctx: Context) -> None:
    """The ledger line of an unexpected fault; the end stays ``internal_error`` when it cannot be written."""
    step = STEPS[max(ctx.state["step"], 1) - 1].__name__.removeprefix("step_")
    try:
        if not record_step(ctx, step, "internal_error", mark="fault"):
            say("ledger_unwritable", "the line of the internal error is not confirmed")
    except Exception as exc:  # vnx-silent-except: the first fault is the one T0 needs; this one is logged
        say("ledger_unwritable", f"{type(exc).__name__}: {exc}")


def lock(state_dir: Path, pr: int, suffix: str = ".lock") -> Optional[int]:
    """The descriptor of the held chain lock, or None when a living process holds it."""
    path = state_path(state_dir, pr).with_suffix(suffix)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def view(state_dir: Path, project_id: str, pr: int) -> Tuple[str, Optional[Dict[str, Any]]]:
    """``(word, state)``: an end code, ``running``, ``unknown``, ``died``, ``no_chain`` or ``state_unreadable``."""
    try:
        state = load_state(state_dir, project_id, pr)
        if state is None:
            return NO_CHAIN, None
        if state["end"]:
            return state["end"]["code"], state
        alive = pid_verdict(state["pid"], state["started_at"])
        if alive is False:  # it can have written its end and left between the two reads
            state = load_state(state_dir, project_id, pr) or state
            return (state["end"]["code"] if state["end"] else "died"), state
    except StateUnreadable:
        return UNREADABLE, None
    return ("running" if alive else "unknown"), state


def waiting_chains(state_dir: Path, project_id: str, open_prs: Optional[Collection[int]]) -> Dict[str, Any]:
    """The chains that no longer run, oldest first, and a count per code. Read only, no lock, no GitHub.

    ``open_prs`` None means unmeasured: then no chain is left out. A listing that fails raises."""
    try:
        names = os.listdir(state_dir / "pr_carry")
    except FileNotFoundError:
        names = []
    counts: Dict[str, int] = {}
    items = []
    for name in sorted(n for n in names if n.endswith(".json")):
        stem = name[:-len(".json")]
        pr = int(stem) if re.fullmatch(r"[1-9][0-9]{0,11}", stem) else None
        word, state = (UNREADABLE, None) if pr is None else view(state_dir, project_id, pr)
        closed = pr is not None and open_prs is not None and pr not in open_prs
        if word == NO_CHAIN or (closed and word != "running"):
            continue
        counts[word] = counts.get(word, 0) + 1
        if word != "running":
            kept = {k: state[k] for k in ("dispatch_id", "head", "step", "progress_at")} if state else {}
            items.append({"pr": name if pr is None else pr, "code": word, **kept})
    items.sort(key=lambda item: item.get("progress_at", 0))  # an unreadable file has no time: it goes first
    return {"counts": counts, "items": items}
