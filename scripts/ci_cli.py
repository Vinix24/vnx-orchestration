#!/usr/bin/env python3
"""vnx ci: wait for the CI of one head, or show the shared snapshot (ADR-120). Exit codes: docs/EXIT_CODES.md."""
from __future__ import annotations

import argparse
import json
import random
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, NamedTuple, NoReturn, Optional

sys.path[:0] = [str(Path(__file__).resolve().parent / "lib")]

import ci_snapshot as cs  # noqa: E402
from project_root import resolve_project_root  # noqa: E402
from secret_patterns import mask  # noqa: E402


class Result(NamedTuple):
    exit: int
    word: str
    run: Optional[Dict[str, Any]] = None


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.exit(2, f"bad_arguments: {mask(message)}\n")


def _typed(pattern: str, kind: Callable[[str], Any]) -> Callable[[str], Any]:
    def argument(text: str) -> Any:
        if not re.fullmatch(pattern, text):
            raise ValueError(text)
        return kind(text)
    return argument


def _say(problem: Optional[cs.NotKnown]) -> None:
    if problem:
        print(f"{problem.code}: {' '.join(mask(problem.said).split())[:200]}", file=sys.stderr)


def _judge(snap: cs.CiSnapshot, reading: cs.Reading, pr: int, head: str, deadline: float, since: bool) -> Result:
    unknown, row = "rate_limited" if reading.blocked else "incomplete", reading.data["prs"].get(str(pr))
    if not reading.fresh:
        return Result(7, reading.reason if reading.reason in cs.NOT_KNOWN else unknown)
    if row is None:
        if not reading.data["complete"] or not since:
            return Result(7, unknown)
        try:
            state = snap.pull_state(pr, deadline)
        except cs.NotKnown as exc:
            _say(exc)
            return Result(7, exc.code)
        return Result(7, unknown) if state == "open" else Result(6, state)
    if row["head"] != head:
        return Result(6, "other_head")
    if row["state"] != cs.OK:
        return Result(7, "no_run" if row["state"] == "no_run" else unknown)
    if row["run"]["status"] != "completed":
        return Result(7, "running", row["run"])
    word = row["run"]["conclusion"]
    return Result(7, unknown) if word is None else Result(0 if word == "success" else 3, word, row["run"])


def wait(snap: cs.CiSnapshot, pr: int, head: str, timeout_s: float, interval_s: float = 30.0,
         on_fresh: Optional[Callable[[cs.Reading], None]] = None) -> Result:
    """A 3 or a 6 needs a reading from after the start: the shared one can be from before a push or a re-run.
    ``on_fresh`` gets every reading that was fresh."""
    started, deadline, best = time.time(), time.monotonic() + timeout_s, Result(7, "incomplete")
    while True:
        late = time.monotonic() >= deadline
        reading = snap.read(interval_s, deadline)
        _say(reading.problem)
        if on_fresh and reading.fresh:
            on_fresh(reading)
        since = reading.data["read_at"] >= started
        found = _judge(snap, reading, pr, head, deadline, since)
        if found.exit in (3, 6) and not since:  # also not through ``best`` at the deadline
            found = Result(7, "rate_limited" if reading.blocked else "incomplete")
        if found.exit != 7:
            return found
        best = best if late else found
        if late:
            return best
        now, last = time.time(), max(reading.data["read_at"], reading.data["tried_at"])
        wake = (last if now - interval_s < last <= now else now) + interval_s * random.uniform(1.0, 1.1)
        wake = max(wake, reading.data["blocked_until"]) if reading.blocked else wake
        time.sleep(max(min(wake - now, deadline - time.monotonic()), 0))


def _status(snap: cs.CiSnapshot, refresh: bool, as_json: bool) -> int:
    reading = snap.read(0.0 if refresh else 30.0, refresh=refresh)
    _say(reading.problem)
    data = reading.data
    shown = {"repo": snap.repo, "login": snap.login, "age_s": round(time.time() - data["read_at"]) if data["read_at"] else None,
             "reason": reading.reason, "blocked_until": data["blocked_until"] if reading.blocked else 0}
    rows = [f"#{n} {pr['head']} {pr['state']} {json.dumps(pr['run'])}" for n, pr in data["prs"].items()]
    print(json.dumps({**shown, "prs": data["prs"]}) if as_json else "\n".join([" ".join(f"{k}={v}" for k, v in shown.items()), *rows]))
    return 0 if data["read_at"] and reading.reason == cs.OK else 7


def main(argv: Optional[List[str]] = None) -> int:
    parser = _Parser(prog="vnx ci", description=__doc__)
    parser.add_argument("--project-root", type=Path, help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="command", required=True)
    waiter, status = sub.add_parser("wait", help="until the CI of this head ended"), sub.add_parser("status", help="the snapshot")
    waiter.add_argument("--pr", type=_typed(r"[1-9][0-9]{0,8}", int), required=True)
    waiter.add_argument("--head", type=_typed(r"[0-9a-f]{40}", str), required=True, help="the full 40 hex")
    waiter.add_argument("--timeout", type=_typed(r"[0-9]{1,4}(\.[0-9]+)?", float), default=30.0, metavar="MINUTES")
    status.add_argument("--refresh", action="store_true", help="ask GitHub first")
    for command in (waiter, status):
        command.add_argument("--json", action="store_true")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    deadline = time.monotonic() + args.timeout * 60 if args.command == "wait" else None
    try:
        snap = cs.CiSnapshot(args.project_root or resolve_project_root(__file__), deadline=deadline)
        if args.command == "status":
            return _status(snap, args.refresh, args.json)
        result = wait(snap, args.pr, args.head, deadline - time.monotonic())
    except cs.NotKnown as exc:
        _say(exc)
        result = Result(7, exc.code)
    shown = {"result": result.word, "pr": getattr(args, "pr", None), "head": getattr(args, "head", None), "run": result.run,
             "exit": result.exit}
    text = f"{result.word} pr={args.pr} head={args.head}" if args.command == "wait" else result.word
    text += f" run={result.run['id']} attempt={result.run['attempt']}" if result.run else ""
    print(json.dumps(shown) if args.json else text)
    return result.exit


if __name__ == "__main__":
    sys.exit(main())
