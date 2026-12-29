#!/usr/bin/env python3
"""vnx merge-result run | status | cancel (ADR-109). Exit 0: a pass (run), found, cancelled; 1: any other or no run; 2: bad call or setting."""
from __future__ import annotations

import argparse, json, os, re, runpy, signal, socket, sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))

import config_registry
import config_store_db
import merge_result_gate as gate
import merge_result_store as mrs
import operator_queue as oq
from project_root import resolve_project_id, resolve_project_root

COMMAND, TTL = "VNX_MERGE_RESULT_COMMAND", "VNX_MERGE_RESULT_HEARTBEAT_TTL_S"
SIGNALS = (signal.SIGINT, signal.SIGTERM)

class _Refused(Exception):
    """A setting or a place that the command does not accept: exit 2."""

def _whole(text: str) -> int:
    if not re.fullmatch(r"[0-9]{1,9}", text) or int(text) < 1:
        raise argparse.ArgumentTypeError("not a whole number above 0")
    return int(text)

def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="vnx merge-result", allow_abbrev=False)
    sub = parser.add_subparsers(dest="cmd", required=True)
    for handler, text in ((_run, "test the merge result of one PR now, and wait"), (_status, "the newest runs of one PR")):
        cmd = sub.add_parser(handler.__name__[1:], help=text, allow_abbrev=False)
        cmd.set_defaults(handler=handler)
        cmd.add_argument("pr", type=_whole)
    cmd.add_argument("--json", action="store_true")  # of status, the last one
    cmd = sub.add_parser("cancel", help="end an open run", allow_abbrev=False)
    cmd.set_defaults(handler=_cancel)
    cmd.add_argument("run_id")
    cmd.add_argument("--reason", required=True)
    return parser

def _say(text: str, file=None) -> None:  # no control character reaches the terminal
    print("".join(c if c.isprintable() else c.encode("unicode_escape").decode() for c in text), file=file, flush=True)

def _setting(key: str, project: str, state: Path) -> str:
    resolver = config_store_db.make_db_resolver(lambda _pid: state, raise_on_error=True)
    value, source = config_registry.resolve_with_source(key, project, resolver, strict_resolver=True)
    if value is None:  # an unreadable source is unknown, never the default
        raise _Refused(f"{key} cannot be read ({source})")
    return value

def _seconds(key: str, project: str, state: Path) -> int:
    try:
        return _whole(_setting(key, project, state).strip())
    except argparse.ArgumentTypeError:
        default = config_registry.CONFIG_REGISTRY[key].default
        _say(f"{key} is not a whole number above 0; using the default {default}", sys.stderr)
        return int(default)

def _source(command: str, root: Path) -> str:
    if command.strip():
        return COMMAND
    try:
        found = runpy.run_path(str(gate._CHECK))["read_config_command"](root)
    except Exception as exc:  # only the announcement: the run reads the file of the merge result itself
        return f"unreadable .vnx/config.yml ({type(exc).__name__})"
    return "pre_push_command of the project" if found else "none found"

def _stop(signum, frame):
    for one in SIGNALS:
        signal.signal(one, signal.SIG_IGN)  # a second signal must not cut off the cleanup
    raise KeyboardInterrupt

def _run(args, project: str, root: Path, state: Path) -> int:
    command = _setting(COMMAND, project, state)
    timeout, beat, ttl = (_seconds(key, project, state) for key in ("VNX_MERGE_RESULT_TIMEOUT_S", "VNX_MERGE_RESULT_HEARTBEAT_S", TTL))
    if ttl < 3 * beat:
        raise _Refused(f"{TTL} must be at least three times VNX_MERGE_RESULT_HEARTBEAT_S")
    _say(f"time limit {timeout}s, command from: {_source(command, root)}")
    before = {one: signal.signal(one, _stop) for one in SIGNALS}
    try:
        done = gate.run_merge_result(project_root=root, state_dir=state, project_id=project, pr_number=args.pr,
                                     command=command or None, timeout_s=timeout, heartbeat_s=beat, stale_after_s=ttl)
    except gate.MergeResultError as exc:
        _say(f"no run started: {exc}", sys.stderr)
        return 1
    except KeyboardInterrupt:
        _say("interrupted: the run is cancelled", sys.stderr)
        return 1
    finally:
        for one, handler in before.items():
            signal.signal(one, handler)
    _say(" ".join(part for part in (done.run_id, done.state, done.reason) if part))
    return 0 if done.state == "pass" else 1

def _view(row: dict, state: Path) -> dict:
    view = {name: row[name] for name in ("run_id", "state", "reason", "started_at", "finished_at")}
    view.update(head=str(row["head_sha"])[:12], base=str(row["base_sha"])[:12], heartbeat_age_s=None, log=None)
    if row["state"] in ("pending", "running"):
        try:
            view["heartbeat_age_s"] = int((datetime.now(timezone.utc) - datetime.fromisoformat(row["heartbeat_at"])).total_seconds())
        except (TypeError, ValueError):  # vnx-silent-except: shown as unknown, never as fresh
            view["heartbeat_age_s"] = "unknown"
    log = state / gate.LOG_DIR / f"{row['run_id']}.log"
    if row["state"] == "fail" and re.fullmatch(r"[0-9a-f]{32}", str(row["run_id"])) and log.is_file():
        view["log"] = str(log)
    return view

def _store(project: str, state: Path) -> mrs.MergeResultStore:
    ttl = timedelta(seconds=_seconds(TTL, project, state))
    return mrs.MergeResultStore(state, project, lambda: datetime.now(timezone.utc), ttl, os.getpid(), socket.gethostname())

def _cancel(args, project: str, root: Path, state: Path) -> int:
    if not args.reason.strip():
        raise _Refused("--reason must say why")
    store = _store(project, state)
    try:
        if store.find(args.run_id) is None:  # asked first: a write would make the store
            _say("no run found")
            return 1
        cancelled = store.cancel(args.run_id, args.reason)
        if cancelled:
            _say(f"{args.run_id} cancelled")
        row = store.find(args.run_id)
    except mrs.StoreUnreadable as exc:
        _say(f"unreadable {exc}", sys.stderr)
        return 1
    if not cancelled:
        _say(f"nothing to cancel: {row['state']}" if row else "no run found")
        return 1
    if row and row["started_at"]:  # the runner sees the cancel at its next heartbeat only
        pid = row["runner_pid"]
        _say(f"a running test goes on until the next heartbeat of its runner, process {pid}, stops it"
             if type(pid) is int and pid > 0 else "a running test ends by itself")
    return 0

def _status(args, project: str, root: Path, state: Path) -> int:
    store = _store(project, state)
    try:
        rows = store.runs(args.pr)
    except mrs.StoreUnreadable as exc:
        _say(f"unreadable {exc}", sys.stderr)
        return 1
    views = [_view(row, state) for row in rows]
    passed = bool(rows) and store.evidence(args.pr, rows[0]["head_sha"], rows[0]["base_sha"]).state == "pass"
    note = "GitHub is not asked: a pass is for one head and one base, and the door compares them with the live ones."
    if args.json:
        print(json.dumps({"pr": args.pr, "runs": views, "newest_pair_pass": passed, "note": note}, indent=2, default=str))
    elif not views:
        _say(f"no runs for PR #{args.pr}")
    else:
        for view in views:
            _say(" ".join(f"{name}={value}" for name, value in view.items() if value is not None))
        _say(note)
        _say(f"newest pair {views[0]['head']} + {views[0]['base']}: {'pass' if passed else 'no pass'}")
    return 0 if views else 1

def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    try:
        project = resolve_project_id()
        if not re.fullmatch(r"[a-z][a-z0-9-]{1,31}", project or ""):  # it becomes a part of a path
            raise _Refused("the project id is not valid")
        cwd, root = Path.cwd().resolve(), resolve_project_root()
        if root not in (cwd, *cwd.parents):  # outside a repository the helper falls back to another checkout
            raise _Refused("the current folder is not in a checkout")
        return args.handler(args, project, root, oq.state_dir_for(project))
    except _Refused as exc:
        _say(str(exc), sys.stderr)
        return 2
    except Exception as exc:  # the name only: the text can hold a path
        _say(f"unexpected error, nothing may be assumed: {type(exc).__name__}", sys.stderr)
        return 1

if __name__ == "__main__":
    sys.exit(main())
