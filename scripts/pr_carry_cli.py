#!/usr/bin/env python3
"""vnx pr-carry: after the accept, carry one PR by itself (ADR-127, ADR-128). Exit codes: docs/EXIT_CODES.md."""
from __future__ import annotations

import argparse
import json
import os
import re
import select
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.path[:0] = [str(Path(__file__).resolve().parent / "lib")]

import open_outcomes  # noqa: E402
import pr_carry  # noqa: E402
import pr_carry_seats  # noqa: E402
from project_root import resolve_project_root  # noqa: E402
from vnx_paths import ensure_env, project_id_from_state_dir  # noqa: E402


class Refused(Exception):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(code)
        self.code, self.detail = code, detail


def _accepted(state_dir: Path, project_id: str, dispatch_id: str) -> None:
    try:
        decisions = open_outcomes.read_outcome_decisions_strict(state_dir / open_outcomes.DECISION_LOG_NAME, project_id)
    except (open_outcomes.DecisionLogUnreadable, OSError) as exc:
        raise Refused("no_accept", f"decision log unreadable: {exc}") from exc
    if decisions.get(dispatch_id, {}).get("decision") != "accept":
        raise Refused("no_accept", "the last outcome decision of this dispatch is not accept")


def _read_commit(value: str) -> str:
    if not re.fullmatch(r"[0-9a-fA-F]{12,40}", value):
        raise argparse.ArgumentTypeError("name the commit that was read: 12 to 40 hexadecimal characters")
    return value.lower()


def _pinned_head(root: Path, pr: int, dispatch_id: str, read: str) -> str:
    command = ["gh", "pr", "view", str(pr), "--json", "headRefOid,headRefName,state"]
    try:
        done = subprocess.run(command, cwd=str(root), capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=20)
        if done.returncode != 0:
            raise Refused("pr_unreadable", done.stderr)
        body = json.loads(done.stdout)
        head, branch, state = body["headRefOid"], body["headRefName"], body["state"]
        if not pr_carry._SHA.fullmatch(head):
            raise ValueError("head")
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as exc:
        raise Refused("pr_unreadable", type(exc).__name__) from exc
    if state != "OPEN":
        raise Refused("pr_closed")
    if branch not in pr_carry_seats.branches_of(dispatch_id):  # a round pushes to the branch of its base
        raise Refused("other_dispatch", "the branch of the PR is not the branch of this dispatch")
    if not head.startswith(read):
        raise Refused("head_moved", "the head of the PR is not the commit that was read")
    return head


def _take_lock(state_dir: Path, project_id: str, pr: int) -> Optional[int]:
    """The lock, or None once a running chain has published itself (the loser of a race waits for that)."""
    deadline = time.monotonic() + pr_carry.LIMITS["publish_seconds"]
    while True:
        fd = pr_carry.lock(state_dir, pr)
        if fd is not None:
            return fd
        if pr_carry.view(state_dir, project_id, pr)[0] in ("running", "unknown") or time.monotonic() >= deadline:
            return None
        time.sleep(0.05)


def _spawn(args: argparse.Namespace, root: Path, state_dir: Path, head: str, lock_fd: int) -> None:
    """Start the chain in its own session, holding the lock, and return once its state is on disk."""
    ready, tell = os.pipe()
    log = pr_carry.state_path(state_dir, args.pr).with_suffix(".log")
    command = [sys.executable, str(Path(__file__).resolve()), "--project-root", str(root), "_run", str(args.pr),
               "--dispatch-id", args.dispatch_id, "--head", head, "--ready-fd", str(tell), "--lock-fd", str(lock_fd),
               "--ci-limit-minutes", str(args.ci_limit_minutes), "--seat-limit-minutes", str(args.seat_limit_minutes),
               "--review-manager", str(args.review_manager), *(["--wait-only"] if args.wait_only else [])]
    try:
        with open(log, "ab") as out:
            child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                                     start_new_session=True, pass_fds=(tell, lock_fd))
        os.close(tell)
        tell = -1
        readable, _, _ = select.select([ready], [], [], pr_carry.LIMITS["publish_seconds"])
        if not readable or os.read(ready, 1) != b"1":
            child.kill()
            raise Refused("start_failed", f"the chain did not start; see {log}")
    except OSError as exc:
        raise Refused("start_failed", type(exc).__name__) from exc
    finally:
        os.close(ready)
        if tell >= 0:
            os.close(tell)


def _start(args: argparse.Namespace, root: Path, state_dir: Path, project_id: str) -> int:
    lock_fd = None
    try:
        if not pr_carry.DISPATCH_ID.fullmatch(args.dispatch_id):
            raise Refused("no_accept", "not a dispatch id")
        lock_fd = _take_lock(state_dir, project_id, args.pr)
        if lock_fd is None:
            word = "already_running"
        else:
            pr_carry.load_state(state_dir, project_id, args.pr)
            _accepted(state_dir, project_id, args.dispatch_id)
            _spawn(args, root, state_dir, _pinned_head(root, args.pr, args.dispatch_id, args.head), lock_fd)
            word = "started"
    except pr_carry.StateUnreadable as exc:
        return _refuse(args, Refused(pr_carry.UNREADABLE, str(exc)))
    except Refused as exc:
        return _refuse(args, exc)
    except OSError as exc:
        return _refuse(args, Refused("start_failed", type(exc).__name__))
    finally:
        if lock_fd is not None:
            os.close(lock_fd)  # the chain keeps the lock through its own descriptor
    print(json.dumps({"result": word, "pr": args.pr}) if args.json else f"{word} pr={args.pr}")
    return 0


def _refuse(args: argparse.Namespace, refused: Refused) -> int:
    pr_carry.say(refused.code, refused.detail)
    print(json.dumps({"result": refused.code, "pr": args.pr}) if args.json else f"{refused.code} pr={args.pr}")
    return 3


def _run(args: argparse.Namespace, root: Path, state_dir: Path, project_id: str) -> int:
    os.set_inheritable(args.lock_fd, False)  # no child of the chain may keep the lock alive

    def publish() -> None:
        os.write(args.ready_fd, b"1")
        os.close(args.ready_fd)

    pr_carry.chain_main(root, state_dir, project_id, args.pr, args.dispatch_id, args.head,
                        args.ci_limit_minutes * 60, publish, args.seat_limit_minutes * 60,
                        args.review_manager, args.wait_only)
    return 0


def _end_facts(state_dir: Path, pr: int, word: str, state: Dict[str, Any]) -> Dict[str, Any]:
    """What the end line adds: the gates and the reason, the findings read from the records, the merge command."""
    detail = state.get("detail") or {}
    facts: Dict[str, Any] = {k: detail[k] for k in ("gates", "reason") if detail.get(k)}
    if word == pr_carry.READY:
        facts["merge"] = f"python3 scripts/pr_merge.py --pr {pr} --dispatch-id {state['dispatch_id']}"
    if word in ("rejected", "needs_reading"):
        try:
            facts["findings"] = pr_carry_seats.findings_on_head(state_dir, state, tuple(detail.get("gates") or ()))
        except Exception as exc:  # the end word still stands; the line says the findings are missing
            pr_carry.say("findings_unreadable", f"{type(exc).__name__}: {exc}")
            facts["findings"] = "unreadable"
    return facts


def _shown(state_dir: Path, pr: int, word: str, state: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    state = state or {}
    end = state.get("end") or {}
    age = round(time.time() - state["progress_at"]) if state else None
    return {"result": word, "pr": pr, "head": state.get("head"), "step": state.get("step"),
            "run_id": end.get("run_id"), "progress_age_s": age,
            **(_end_facts(state_dir, pr, word, state) if end else {})}


def _line(shown: Dict[str, Any]) -> str:
    word = {"died": f"died at step {shown['step']}", "timed_out": f"timed_out in step {shown['step']}"}.get(
        shown["result"], shown["result"])
    said = {k: v if isinstance(v, (str, int)) else json.dumps(v) for k, v in shown.items() if v is not None}
    return " ".join([word, *(f"{k}={v}" for k, v in said.items() if k != "result")])


def _exit_of(word: str) -> int:
    if word in (pr_carry.READY, pr_carry.MERGED):
        return 0
    if word == "died":
        return 8
    if word in ("running", "unknown", "wait_timeout", "ci_unknown", pr_carry.NO_CHAIN, "timed_out",
                "seats_unknown", "head_unknown", "review_outcome_unknown", "merge_unknown"):
        return 7
    return 3


def _wait(args: argparse.Namespace, root: Path, state_dir: Path, project_id: str) -> int:
    deadline = time.monotonic() + args.timeout * 60
    while True:
        word, state = pr_carry.view(state_dir, project_id, args.pr)
        if word not in ("running", "unknown"):
            break
        if time.monotonic() >= deadline:
            word = "wait_timeout" if word == "running" else word
            break
        time.sleep(max(min(0.5, deadline - time.monotonic()), 0))
    shown = _shown(state_dir, args.pr, word, state)
    print(json.dumps(shown) if args.json else _line(shown))
    return _exit_of(word)


def _status(args: argparse.Namespace, root: Path, state_dir: Path, project_id: str) -> int:
    shown = _shown(state_dir, args.pr, *pr_carry.view(state_dir, project_id, args.pr))
    print(json.dumps(shown) if args.json else _line(shown))
    return 7 if shown["result"] in (pr_carry.NO_CHAIN, pr_carry.UNREADABLE) else 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="vnx pr-carry", description=__doc__)
    parser.add_argument("--project-root", type=Path, help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="command", required=True)
    start = sub.add_parser("start", help="start or continue the chain of one accepted PR")
    wait = sub.add_parser("wait", help="until the chain ended")
    status = sub.add_parser("status", help="one chain")
    run = sub.add_parser("_run")
    for command, handler in ((start, _start), (wait, _wait), (status, _status), (run, _run)):
        command.set_defaults(handler=handler)
        command.add_argument("pr", type=int)
        command.add_argument("--json", action="store_true")
    for command in (start, run):
        command.add_argument("--dispatch-id", required=True)
        command.add_argument("--ci-limit-minutes", type=float, default=pr_carry.LIMITS["ci_minutes"])
        command.add_argument("--seat-limit-minutes", type=float, default=pr_carry.LIMITS["seat_minutes"])
        command.add_argument("--head", required=True, type=_read_commit, help="the commit that was read")
        command.add_argument("--wait-only", action="store_true", help="ask no seat for a review, only wait")
        command.add_argument("--review-manager", type=Path, default=pr_carry_seats.MANAGER, help=argparse.SUPPRESS)
    wait.add_argument("--timeout", type=float, default=pr_carry.LIMITS["wait_minutes"], metavar="MINUTES")
    run.add_argument("--ready-fd", type=int, required=True)
    run.add_argument("--lock-fd", type=int, required=True)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = _parser().parse_args(argv)
    if args.pr <= 0:
        _parser().error("the PR number is a positive integer")
    root = (args.project_root or resolve_project_root(__file__)).resolve()
    state_dir = Path(ensure_env()["VNX_STATE_DIR"])
    project_id = project_id_from_state_dir(state_dir)
    if not project_id:
        pr_carry.say("no_project", f"no project id for the state dir {state_dir}")
        return 3
    return args.handler(args, root, state_dir, project_id)


if __name__ == "__main__":
    sys.exit(main())
