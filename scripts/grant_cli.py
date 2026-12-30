#!/usr/bin/env python3
"""vnx grant propose | show | list | accept | revoke | run | sync | report, with the exit codes of ADR-116, decision 4.
The first word on stderr is the reason code. An error text holds no path, argument or role."""
from __future__ import annotations

import argparse
import json
import logging.handlers
import os
import re
import select
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import time
import warnings
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))

import dispatch_id_use
import operator_queue as oq
import operator_queue_ask as qa
import secret_patterns
import standing_grant_scope as scope
import standing_grants as sg
from project_root import resolve_project_id, resolve_project_root

STATUS = {"unexpected": 1, "ledger_unwritable": 4, "ledger_unreadable": 5, "disabled": 6}  # else InputRefused 2, Refused 3
RAN = {"done": 0, "failed": 7, "in_progress": 8, "unknown": 9}  # the exit code of `run` for the state of the use
DOOR = Path(__file__).resolve().parent.parent / "bin" / "vnx"  # of the fabric that runs this file
PROGRAM_PATH, CHILD_ENV = "/usr/bin:/bin", {"PATH": "/usr/bin:/bin", "LC_ALL": "C"}  # of a measurement; never from the caller
OUTPUT_MAX, KILL_WAIT_S = 2 ** 20, 5.0

class _Parser(argparse.ArgumentParser):
    def error(self, message):  # the message repeats the argument, so it is not printed
        self.exit(2, "input_invalid wrong arguments\n" + self.format_usage())

def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="vnx grant", allow_abbrev=False)
    sub, commands = parser.add_subparsers(dest="cmd", required=True), {}
    for run, text, *ids in ((_propose, "write one proposal and ask the operator"), (_list, "every proposal with its state"),
                            (_show, "one proposal with every item in full", "proposal_sha256"),
                            (_accept, "write the grant of an answered point", "point_id"), (_revoke, "take a grant back", "grant_id"),
                            (_run, "claim one item of a grant and execute it once", "grant_id"),
                            (_sync, "open missing points and settle the claims of a process that is gone"),
                            (_report, "what the grants were used for since a date")):
        cmd = commands[run] = sub.add_parser(run.__name__[1:], help=text, allow_abbrev=False)  # a part of a flag is unknown
        cmd.set_defaults(run=run)
        cmd.add_argument("--json", action="store_true")
        [cmd.add_argument(one) for one in ids]
    commands[_report].add_argument("--since", type=_since, required=True, help="YYYY-MM-DD, or a full time with an offset")
    commands[_revoke].add_argument("--reason", required=True)
    commands[_run].add_argument("--item", required=True)
    commands[_run].add_argument("--seq", type=int, help="1 to times of the item; required when times is above 1")
    ask = commands[_propose]
    for flag, kind, text in (("--holder", str, "<project>/<role>"), ("--action", str, f"{sg.PLAN_TASK} or {sg.MEASUREMENT}"),
                             ("--scope-ref", str, "the plan or the list, a file in this project"), ("--max-uses", int, None)):
        ask.add_argument(flag, type=kind, required=True, help=text)
    ask.add_argument("--expires-at", type=sg.am._parse_ts, help="YYYY-MM-DDTHH:MM:SSZ; needed to repeat the same proposal")
    items = ask.add_mutually_exclusive_group(required=True)
    items.add_argument("--item", action="append", help=f"a deliverable id, only for {sg.PLAN_TASK}; repeatable")
    items.add_argument("--items-file", help="a JSON list of items, or - for stdin")
    return parser

def _out(args, data: dict, lines: list) -> int:  # a line never carries a control character to the terminal
    print(json.dumps(data, indent=2, default=dict) if args.json else "\n".join(
        "".join(c if c.isprintable() else c.encode("unicode_escape").decode() for c in line) for line in lines))
    return 0

def _asked(one: sg.Proposal) -> dict:
    return {"proposal_sha256": (sha := one.proposal_sha256), "point_id": oq.point_id(one.project_id, qa.BRON["besluit"], f"grant:{sha}", 1),
            "question": sg.question(one), "copy_block": sg.copy_block(sha), "expires_at": one.expires_at}

def _checkout() -> tuple:
    cwd, root = Path.cwd().resolve(), resolve_project_root()
    if root not in (cwd, *cwd.parents):  # outside a repository the helper falls back to another checkout
        raise sg.InputRefused("input_invalid", "the current folder is not in a checkout")
    return cwd, root

def _open_point(project: str, state: Path, data: dict, opened_by, now: datetime) -> bool:  # False: the point was there
    try:
        return qa.ask(project, bron="besluit", ref=f"grant:{data['proposal_sha256']}", vraag=data["question"], opened_by=opened_by(),
                      kopieerblok=data["copy_block"], sluit_bij="an answer, or expires_at", now=now.isoformat(), state_dir=state) is not None
    except Exception as exc:  # its text can hold a path; the line stands, so the caller has to know the way on
        code = {oq.QueueUnreadable: "ledger_unreadable"}.get(type(exc), "ledger_unwritable" if isinstance(exc, OSError) else "unexpected")
        raise sg.GrantError(code, f"the proposal stands without a point ({type(exc).__name__}); run vnx grant sync, or repeat the same "
                                  f"vnx grant propose with --expires-at {data['expires_at']}") from None

def _propose(args, project: str, state: Path, now: datetime) -> int:
    try:
        items = [{"id": one} for one in args.item] if args.items_file is None else json.loads(
            (sys.stdin.buffer.read() if args.items_file == "-" else Path(args.items_file).read_bytes()).decode())
    except (OSError, ValueError, RecursionError):
        raise sg.InputRefused("input_invalid", "--items-file cannot be read as UTF-8 JSON") from None
    cwd, root = _checkout()
    data = _asked(sg.propose(state, project_id=project, holder_role=args.holder, action=args.action, scope_ref=args.scope_ref,
                             items=items, max_uses=args.max_uses, expires_at=args.expires_at, root=root, cwd=cwd, now=now))
    _open_point(project, state, data, lambda: sg.caller(cwd)[0], now)
    return _out(args, data, [f"{name}: {value}" for name, value in data.items()])

def state_name(proposal: sg.Proposal, grant, claims: int, asked: bool, answered: bool, now: datetime) -> str:
    """The one state of a proposal; the first row that applies wins, in the order of the refusals of ADR-116.
    | revoked | the grant has a ``revoked`` line |
    | expired | now is ``expires_at`` or later, with or without a grant |
    | used_up, then granted | there is a grant; used_up: with ``max_uses`` claims |
    | proposed_not_asked | the point is not in the inbox |
    | answered_not_accepted, then asked | the point has an answer, also one that ``accept`` will refuse; it has none |
    """
    if grant is not None and grant.revoked_at is not None:
        return "revoked"
    if now >= sg.am._parse_ts(proposal.expires_at):
        return "expired"
    if grant is not None:
        return "used_up" if claims >= proposal.max_uses else "granted"
    return "proposed_not_asked" if not asked else "answered_not_accepted" if answered else "asked"

def _open(claims) -> list:
    return [f"open claim {one.item_id}#{one.seq} {sg.state_of(one)}" for one in claims if one.outcome is None]

def _rows(project: str, state: Path, now: datetime) -> list:
    fold = sg.read_fold(state, project)
    opened, answered = ({one["point_id"] for one, _ in sg._inbox(state, project, kind, "kind")}  # unreadable: the refusal of accept
                        for kind in ("opened", "answer"))
    grants, rows = {one.proposal_sha256: one for one in fold.grants.values()}, []
    for sha, one in fold.proposals.items():
        data, grant = {**vars(one), **_asked(one)}, grants.get(sha)
        claims = [use for use in fold.executions.values() if grant is not None and use.grant_id == grant.grant_id]
        rows.append({**data, "claims": len(claims), "grant_id": grant and grant.grant_id, "open": _open(claims), "state": state_name(
            one, grant, len(claims), data["point_id"] in opened, data["point_id"] in answered, now)})
    return rows

def _show(args, project: str, state: Path, now: datetime) -> int:
    data = next((one for one in _rows(project, state, now) if one["proposal_sha256"] == args.proposal_sha256), None)
    if data is None:
        raise sg.InputRefused("input_invalid", "the ledger has no proposal with this full hash")
    named = ("proposal_sha256", "point_id", "question", "copy_block", "project_id", "holder_role", "action", "scope_ref",
             "scope_sha256", "max_uses", "expires_at", "state", "grant_id")
    return _out(args, data, [*(f"{name}: {data[name] or 'none'}" for name in named), *data["open"],
                             *("item " + json.dumps(dict(item)) for item in data["items"])])

def _list(args, project: str, state: Path, now: datetime) -> int:
    rows = _rows(project, state, now)
    return _out(args, {"proposals": rows}, [
        f"{one['proposal_sha256'][:12]} {one['holder_role']} {one['action']} {len(one['items'])} items, {one['claims']}/{one['max_uses']} "
        f"claims, until {one['expires_at']}: {', '.join([one['state'], *one['open']])}" for one in rows] or ["no proposals"])

def _role() -> "str | None":
    try:
        return sg.caller(Path.cwd())[0]
    except sg.Refused:  # the ledger then says null: accept and revoke take no authority from a role
        return None

def _accept(args, project: str, state: Path, now: datetime) -> int:
    grant = sg.accept(state, project, args.point_id, accepted_by=_role(), now=now)
    return _out(args, vars(grant), [f"{grant.grant_id} granted {grant.ts}, revoked: {grant.revoked_at or 'no'}"])

def _revoke(args, project: str, state: Path, now: datetime) -> int:
    before = sg.is_revoked(state, project, args.grant_id)
    grant, claims = sg.revoke(state, project, args.grant_id, reason=args.reason, revoked_by=_role(), now=now)
    data = {**vars(grant), "revoked_before": before, "open": _open(claims)}
    return _out(args, data, [f"{grant.grant_id} {'was revoked before, at' if before else 'revoked'} {grant.revoked_at}", *data["open"]])

def _seq(args, project: str, state: Path, cwd: Path) -> int:
    """``--seq``, or 1 for an item that runs once. The refusals that `claim` tests before the number stay first."""
    if args.seq is not None:
        return args.seq
    role, _ = sg._asker(state, project, cwd)
    _, proposal, _ = sg._find_use(sg.read_fold(state, project), role, args.grant_id, args.item, 1)
    if any(one["id"] == args.item and one.get("times", 1) > 1 for one in proposal.items):
        raise sg.InputRefused("input_invalid", "--seq is required, this item may run more than once")
    return 1

def _result(reason, exit_code=None, reference=None, since=None) -> dict:  # the result fields of `record_result`
    return {"outcome": "failed" if reason else "done", "reason": reason, "exit_code": exit_code, "reference": reference,
            "duration_ms": None if since is None else int((time.monotonic() - since) * 1000)}

def run_plan_task(deliverable_id: str, *, grant_id: str, execution: int, project_id: str, state_dir: Path, root: Path) -> dict:
    """Promote the deliverable when it is ``proposed`` and run ``vnx dispatch <id>``; the result fields, it never raises."""
    since, reference = time.monotonic(), None
    try:
        try:
            state = dispatch_id_use.row_state(state_dir, project_id, deliverable_id)
        except (OSError, sqlite3.Error):  # not readable is not `ready`
            state = None
        said = None if state == "ready" else "not_startable: the state is not proposed or ready"
        if state == "proposed":
            import planning_cli  # lazy: only this action needs it
            said = planning_cli.promote_under_grant(state_dir, project_id, deliverable_id, grant_id=grant_id, execution=execution)
        if said is not None:
            print(f"promote_refused {said}", file=sys.stderr)
            return _result("promote_refused", since=since)
        env = {name: value for name, value in os.environ.items() if not name.startswith("VNX_OVERRIDE_")}
        try:  # its stdout goes to our stderr; an interrupt of this process does not kill it, as `subprocess.run` would
            door = subprocess.Popen([str(DOOR), "dispatch", deliverable_id], cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=2)
        except OSError:
            return _result("start_failed", since=since)
        reference = f"dispatch:{deliverable_id}"
        code = door.wait()
        return _result("door_failed" if code else None, code if code >= 0 else None, reference, since)
    except Exception:  # vnx-silent-except: the reason in the ledger is the failure (ADR-116); its text can hold a path
        return _result("internal_error", reference=reference, since=since)

def _kill_group(child: subprocess.Popen) -> None:
    """Kill the group and wait until it is empty. The signal goes again each time: a member can fork during the first one."""
    until = time.monotonic() + KILL_WAIT_S  # a process that hangs in the kernel may not hold `run` for ever
    while time.monotonic() < until:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            return
        except PermissionError:  # macOS: only ended processes are left, and nobody has waited for them yet
            pass
        child.poll()
        time.sleep(0.01)

def _collect(child: subprocess.Popen, until: float) -> tuple:
    """(reason, output). Without a reason the child ended by itself, and only then it is waited for: its id stays its own."""
    data, pipe = bytearray(), child.stdout.fileno()
    while (left := until - time.monotonic()) > 0:
        if not select.select([pipe], [], [], left)[0]:
            break
        if not (part := os.read(pipe, 65536)):
            try:
                child.wait(max(0, until - time.monotonic()))
            except subprocess.TimeoutExpired:
                break
            return None, bytes(data)
        data += part
        if len(data) > OUTPUT_MAX:
            return "output_too_large", b""
    return "timeout", b""

def _store(data: bytes, output: Path) -> None:
    """Write the masked output to a new file; a file that is not whole does not stay."""
    try:
        text = secret_patterns.mask(data.decode("utf-8", "replace")).encode()
    except Exception:  # vnx-silent-except: the fixed text shows the failure (ADR-116, decision 8)
        text = b"the output could not be masked"
    fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
    except BaseException:
        os.unlink(output)
        raise

def run_measurement(item, *, root: Path, output: Path) -> dict:
    """Start the approved command, literally and without a shell; the result fields, it never raises."""
    since, child = time.monotonic(), None
    try:
        argv = list(item["argv"])
        measured = scope.READ_ONLY_PROGRAMS.get(argv[0])
        program = None if measured is None else shutil.which(argv[0], path=PROGRAM_PATH)
        if program is None:
            return _result("start_failed", since=since)
        try:
            child = subprocess.Popen(argv, executable=program, cwd=root, env=CHILD_ENV, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, close_fds=True, start_new_session=True)
        except (OSError, ValueError):
            return _result("start_failed", since=since)
        reason, data = _collect(child, since + item["timeout_s"])
        if reason is not None:
            return _result(reason, since=since)
        _store(data, output)
        code = child.returncode
        return _result(None if code in measured else "nonzero_exit", code if code >= 0 else None, f"{output.parent.name}/{output.name}", since)
    except Exception:  # vnx-silent-except: the reason in the ledger is the failure (ADR-116); its text can hold a path
        return _result("internal_error", since=since)
    finally:
        if child is not None:
            if child.returncode is None:  # a limit, or an error or interrupt of this process
                _kill_group(child)
            child.stdout.close()

def _output_folder(state: Path) -> Path:
    folder = state / sg.OUTPUT_DIR
    try:
        folder.mkdir(0o700)
    except FileExistsError:
        pass  # what is there is checked below
    info = os.lstat(folder)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        raise OSError("the output folder is not a folder of this user")
    return folder

def _execute(use: sg.Execution, state: Path, root: Path) -> dict:
    try:
        fold = sg.read_fold(state, use.project_id)
        proposal = fold.proposals[fold.grants[use.grant_id].proposal_sha256]
        if sg.is_revoked(state, use.project_id, use.grant_id) is not False:
            return _result("revoked_before_start")
        if proposal.action == sg.MEASUREMENT:
            item = next(one for one in proposal.items if one["id"] == use.item_id)
            return run_measurement(item, root=root, output=_output_folder(state) / f"{use.grant_id}-{use.execution}.txt")
        return run_plan_task(use.item_id, grant_id=use.grant_id, execution=use.execution, project_id=use.project_id,
                             state_dir=state, root=root)
    except Exception:  # vnx-silent-except: every exception after the claim is this reason in the ledger, and exit 7
        return _result("internal_error")

def _run(args, project: str, state: Path, now: datetime) -> int:
    cwd, root = _checkout()
    seq = _seq(args, project, state, cwd)
    use = sg.claim(state, project, args.grant_id, args.item, seq, root=root, cwd=cwd, now=datetime.now(timezone.utc))
    if use.fresh:
        result = _execute(use, state, root)
        try:
            use = sg.record_result(state, project, use.grant_id, use.execution, **result, written_by="run", now=datetime.now(timezone.utc))
        except Exception as exc:
            raise sg.LedgerUnwritable("ledger_unwritable", f"the claim stays open ({getattr(exc, 'code', type(exc).__name__)}); "
                                                           "vnx grant sync settles it") from None
    data = {**{name: value for name, value in vars(use).items() if name != "fresh"}, "state": (name := sg.state_of(use))}
    lines = [f"{use.grant_id} {use.item_id}#{use.seq} {name}, reason: {use.reason or 'none'}, reference: {use.reference or 'none'}"]
    if use.spec_sha256 is None:  # a measurement; its output itself is never printed
        data["output"] = str(state / use.reference) if use.reference else None
        code, spent = ("none" if one is None else one for one in (use.exit_code, use.duration_ms))
        lines.append(f"exit code: {code}, duration: {spent} ms, output: {data['output'] or 'none'}")
    _out(args, data, lines)
    return RAN[name]

def _settle(use: sg.Execution, action: str, state: Path, project: str, now: datetime) -> bool:
    """Write ``done`` when the door knows the dispatch of this claim; False leaves it ``unknown``."""
    try:
        known = action == sg.PLAN_TASK and dispatch_id_use.has_receipt(state, use.item_id, corrupt_counts=False) is True
    except Exception:  # vnx-silent-except: receipts that cannot be read prove nothing; the answer shows the claim as unknown
        known = False
    if known:
        sg.record_result(state, project, use.grant_id, use.execution, outcome="done", reason="door_knows", exit_code=None,
                         duration_ms=None, reference=f"dispatch:{use.item_id}", written_by="sync", now=now)
    return known

def sync(state_dir: Path, project_id: str, *, now: datetime) -> dict:
    """Open the missing points and settle the claims whose process is gone: ``opened``, ``settled`` and ``unknown``.
    The first failure is raised after the last step, with this answer in its ``answer``."""
    answer, failed = {"opened": [], "settled": [], "unknown": []}, []
    for one in _rows(project_id, state_dir, now):
        try:
            if one["state"] == "proposed_not_asked" and _open_point(project_id, state_dir, one, lambda: one["proposed_by"], now):
                answer["opened"].append(one["proposal_sha256"])
        except sg.GrantError as exc:
            failed.append(exc)
    gone = [key for key, use in sg.read_fold(state_dir, project_id).executions.items() if sg.state_of(use) == "unknown"]
    fold = sg.read_fold(state_dir, project_id)  # again: a `run` can write its outcome and end between the read and the probe
    for use in (fold.executions[key] for key in gone):
        if use.outcome is not None:
            continue
        kind = "unknown"
        try:
            if _settle(use, fold.proposals[fold.grants[use.grant_id].proposal_sha256].action, state_dir, project_id, now):
                kind = "settled"
        except sg.GrantError as exc:
            failed.append(exc)
        answer[kind].append({name: getattr(use, name) for name in ("grant_id", "execution", "item_id", "seq")})
    if failed:
        failed[0].answer = answer
        raise failed[0]
    return answer

def _sync(args, project: str, state: Path, now: datetime) -> int:
    failed = None
    try:
        answer = sync(state, project, now=now)
    except sg.GrantError as exc:
        failed, answer = exc, getattr(exc, "answer", None)
        if answer is None:
            raise
    after = {"settled": "done, the door knows it", "unknown": "unknown, VNX never runs this item again by itself"}
    _out(args, answer, [*(f"opened the point of {sha[:12]}" for sha in answer["opened"]), *(
        f"{one['grant_id']} {one['item_id']}#{one['seq']} {text}" for kind, text in after.items() for one in answer[kind])]
        or ["nothing to settle"])
    if failed is not None:  # what did succeed is on stdout
        raise failed
    return 0

def _since(text: str) -> datetime:
    """``YYYY-MM-DD`` is the start of that day in the zone of this machine; a full time needs its offset."""
    value = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        try:
            return value.astimezone()
        except OverflowError:  # argparse only refuses a ValueError
            raise ValueError("the date is out of range") from None
    if value.tzinfo is None:
        raise ValueError("a time needs an offset")
    return value

def _use(use: sg.Execution, fold: sg.Fold) -> dict:
    """One claim as `report` gives it. `state_of` calls a process it cannot read alive, so that claim is ``open`` (ADR-116, d.3)."""
    return {"ts": use.ts, "role": use.role, "action": fold.proposals[fold.grants[use.grant_id].proposal_sha256].action,
            "item_id": use.item_id, "grant_id": use.grant_id, "execution": use.execution,
            "outcome": use.outcome or {"in_progress": "open", "unknown": "unknown"}[sg.state_of(use)],
            "reference": use.reference and sg._masked(use.reference)}

def report(state_dir: Path, project_id: str, *, since: datetime, now: datetime) -> dict:
    """The claims since ``since`` and every open claim (ADR-116, decision 7). It never raises and writes no line."""
    data = {"answer": "not_readable", "reason": None, "uses": [], "open": []}
    try:
        if since > now:
            return {**data, "reason": "input_invalid the date is later than now"}
        fold = sg.read_fold(state_dir, project_id)
        for use in fold.executions.values():
            recent = sg.am._parse_ts(use.ts) >= since
            if recent or use.outcome is None:
                entry = _use(use, fold)
                data["uses"] += [entry] if recent else []
                data["open"] += [entry] if use.outcome is None else []
        points = [at for line, at in sg._inbox(state_dir, project_id, "opened", "kind") if str(line.get("ref")).startswith("grant:")]
        if points and (fold.first_ts is None or since < fold.first_ts and min(points) < fold.first_ts):
            data["reason"] = "ledger_unreadable the inbox has a grant point from before the first ledger line"
        else:
            data["answer"] = "used" if data["uses"] else "zero"
    except sg.GrantError as exc:
        data["reason"] = str(exc)
    except Exception as exc:  # vnx-silent-except: the answer stays not_readable; the text can hold a path
        data["reason"] = f"unexpected {type(exc).__name__}"
    return data

def _report(args, project: str, state: Path, now: datetime) -> int:
    if args.since > now:
        raise sg.InputRefused("input_invalid", "--since is later than now")
    data = report(state, project, since=args.since, now=now)
    off = [] if sg.enabled(project, state) else ["standing grants are off; what happened before stays readable"]
    if args.json and off:
        print(off[0], file=sys.stderr)  # stdout is the dict alone
    uses, still_open = ([f"{one['ts']} {one['role']} {one['action']} {one['item_id']} {one['grant_id']}#{one['execution']} "
                         f"{one['outcome']} {one['reference'] or 'none'}" for one in data[name]] for name in ("uses", "open"))
    unread = data["answer"] == "not_readable"
    last = f"not readable: {data['reason']}" if unread else f"used {len(uses)} times"
    _out(args, data, [*off, *uses, *(f"open claim {line}" for line in still_open), last])
    return STATUS["ledger_unreadable"] if unread else 0

def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    warnings.simplefilter("ignore")  # python prints one at once, with a path, before the code
    late = logging.handlers.MemoryHandler(10000, logging.CRITICAL + 1, logging.StreamHandler(sys.stderr))
    logging.getLogger().addHandler(late)  # a log line waits until the end: the first word on stderr is the code
    try:
        project = resolve_project_id()
        if not sg.am._is_project(project):  # it becomes a part of a path
            raise sg.InputRefused("input_invalid", "the project id is not valid")
        return args.run(args, project, oq.state_dir_for(project), datetime.now(timezone.utc))
    except sg.GrantError as exc:
        print(exc, file=sys.stderr)
        return STATUS.get(exc.code, 2 if isinstance(exc, sg.InputRefused) else 3)
    except Exception as exc:
        print(f"unexpected error, nothing may be assumed: {type(exc).__name__}", file=sys.stderr)
        return 1
    finally:
        logging.getLogger().removeHandler(late)
        late.close()

if __name__ == "__main__":
    sys.exit(main())
