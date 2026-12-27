#!/usr/bin/env python3
"""vnx grant propose | show | list | accept | revoke, with the exit codes of ADR-116, decision 4.
The first word on stderr is the reason code. An error text holds no path, argument or role."""
from __future__ import annotations

import argparse
import json
import logging.handlers
import sys
import warnings
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))

import operator_queue as oq
import operator_queue_ask as qa
import standing_grants as sg
from project_root import resolve_project_id, resolve_project_root

STATUS = {"unexpected": 1, "ledger_unwritable": 4, "ledger_unreadable": 5, "disabled": 6}  # else InputRefused 2, Refused 3

class _Parser(argparse.ArgumentParser):
    def error(self, message):  # the message repeats the argument, so it is not printed
        self.exit(2, "input_invalid wrong arguments\n" + self.format_usage())

def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="vnx grant", allow_abbrev=False)
    sub, commands = parser.add_subparsers(dest="cmd", required=True), {}
    for run, text, *ids in ((_propose, "write one proposal and ask the operator"), (_list, "every proposal with its state"),
                            (_show, "one proposal with every item in full", "proposal_sha256"),
                            (_accept, "write the grant of an answered point", "point_id"), (_revoke, "take a grant back", "grant_id")):
        cmd = commands[run] = sub.add_parser(run.__name__[1:], help=text, allow_abbrev=False)  # a part of a flag is unknown
        cmd.set_defaults(run=run)
        cmd.add_argument("--json", action="store_true")
        [cmd.add_argument(one) for one in ids]
    commands[_revoke].add_argument("--reason", required=True)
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

def _propose(args, project: str, state: Path, now: datetime) -> int:
    try:
        items = [{"id": one} for one in args.item] if args.items_file is None else json.loads(
            (sys.stdin.buffer.read() if args.items_file == "-" else Path(args.items_file).read_bytes()).decode())
    except (OSError, ValueError, RecursionError):
        raise sg.InputRefused("input_invalid", "--items-file cannot be read as UTF-8 JSON") from None
    cwd, root = Path.cwd().resolve(), resolve_project_root()
    if root not in (cwd, *cwd.parents):  # outside a repository the helper falls back to another checkout
        raise sg.InputRefused("input_invalid", "the current folder is not in a checkout")
    data = _asked(sg.propose(state, project_id=project, holder_role=args.holder, action=args.action, scope_ref=args.scope_ref,
                             items=items, max_uses=args.max_uses, expires_at=args.expires_at, root=root, cwd=cwd, now=now))
    try:
        qa.ask(project, bron="besluit", ref=f"grant:{data['proposal_sha256']}", vraag=data["question"], opened_by=sg.caller(cwd)[0],
               kopieerblok=data["copy_block"], sluit_bij="an answer, or expires_at", now=now.isoformat(), state_dir=state)
    except Exception as exc:  # its text can hold a path; the line stands, so the caller has to know the way on
        code = {oq.QueueUnreadable: "ledger_unreadable"}.get(type(exc), "ledger_unwritable" if isinstance(exc, OSError) else "unexpected")
        raise sg.GrantError(code, f"the proposal stands without a point ({type(exc).__name__}); repeat the same vnx grant propose "
                                  f"with --expires-at {data['expires_at']}") from None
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
