#!/usr/bin/env python3
"""vnx action classes|offer|claim|result|list|revisions|resolve|decide|withdraw|sweep|proof-check|proof-accept|proof|repair|probe (ADR-118 decision 12): the approval box for a program, contract ``vnx-action/1``.

Every answer is one JSON object on stdout, a refusal and an error too. A new command: a function and a row below."""
from __future__ import annotations

import argparse
import contextlib
import dataclasses
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, NoReturn, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))

import action_claim
import action_classes
import action_content
import action_decide
import action_list
import action_offer
import action_operator
import action_point
import action_probe
import action_proof
import action_repair
import action_resolve
import action_result
import action_revisions
import action_screen
import action_settings
import content_class
from action_classes import ActionRefused, exit_code
from action_output import masked
from agent_message_roles import load_roles, role_for
from forge_project_target import project_checkout_path
from operator_queue import state_dir_for
from vnx_ids import PROJECT_ID_RE

CONTRACT, MAX_STDIN = "vnx-action/1", 1024 * 1024
RUN_EXIT = {"passed": 0, "partial": 3, "failed": 4}  # decision 11: ``ok`` is true for each, because the run is recorded
ANSWERED_WAIT_S, SWEEP_WAIT_S = 2.0, 10.0  # for the inbox: a claim needs its exit code within the lease, a timer has time
_WHOLE_ID = "Type the whole proposal id: "


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:  # the message repeats what was typed, so it is left out
        raise ActionRefused("input_invalid")


def _project_root(project_id: str) -> Path:
    """The checkout of a registered project; the folder of the caller does not decide it."""
    root = project_checkout_path(project_id) if PROJECT_ID_RE.fullmatch(project_id) else None
    if root is None or not root.is_absolute():
        raise ActionRefused("project_unknown")
    return root


def _stdin(refusal: str = "input_invalid",
           parse: Callable[[bytes], Dict[str, Any]] = action_content.parse) -> Dict[str, Any]:
    """The one JSON object on stdin. A terminal is refused, so the command never waits for a person."""
    try:
        data = b"" if sys.stdin.isatty() else sys.stdin.buffer.read(MAX_STDIN + 1)
        if len(data) <= MAX_STDIN:
            return parse(data)
    except (ActionRefused, OSError, ValueError, AttributeError):  # a closed stdin is None
        pass  # vnx-silent-except: refused on the next line, outside the except
    raise ActionRefused(refusal, "stdin")


def _role() -> Optional[str]:
    try:
        return role_for(Path.cwd(), load_roles()).role
    except Exception:  # vnx-silent-except: the role decides nothing, and null in the ledger says that it is not known
        return None


def _offer(args: argparse.Namespace) -> Mapping[str, Any]:
    root, state_dir = _project_root(args.project), state_dir_for(args.project)
    return dataclasses.asdict(action_offer.offer(_stdin(), project_id=args.project, project_root=root,
                                                 state_dir=state_dir, role=_role(), now=datetime.now(timezone.utc)))


def _claim(args: argparse.Namespace) -> Mapping[str, Any]:
    """Always the real ledger: no argument leads to that of the probe, where the switch does not count."""
    root, state_dir, data = _project_root(args.project), state_dir_for(args.project), _stdin()
    action_offer._form(data, {"content": lambda value: True})  # what stands in it has its own codes
    return dataclasses.asdict(action_claim.claim(
        state_dir / "action_proposals.ndjson", args.project, args.proposal_id, content=data["content"],
        observed_account=args.observed_account, project_root=root, now=datetime.now(timezone.utc)))


def _result(args: argparse.Namespace) -> Mapping[str, Any]:
    """The real ledger, as for ``claim``. No setting is read, so what was claimed can also end with the box ``off``."""
    _project_root(args.project)
    claim = int(args.claim) if re.fullmatch("[1-9][0-9]{0,15}", args.claim) else None  # None is refused as ``claim``
    return dataclasses.asdict(action_result.result(
        state_dir_for(args.project) / "action_proposals.ndjson", args.project, args.proposal_id, claim=claim,
        outcome=args.outcome, data=_stdin(), now=datetime.now(timezone.utc)))


def _repair(args: argparse.Namespace) -> Mapping[str, Any]:
    """The gate comes before the first read, and only the ids that the operator saw become ``unknown``."""
    _project_root(args.project)
    action_operator.need_operator()
    ledger = state_dir_for(args.project) / ("action_probe.ndjson" if args.probe else "action_proposals.ndjson")
    basis = "restored" if args.restored else "clock" if args.clock else "damaged"
    shown = action_repair.plan(ledger, args.project, basis=basis, now=datetime.now(timezone.utc))
    lines = [f"Repair of {ledger.name}, basis {basis}.",
             f"Damaged parts: {len(shown.before.damaged)}. Missing numbers: {len(shown.before.missing)}.",
             f"Proposals that become unknown: {len(shown.unknown)}.", *(f"  {own}" for own in shown.unknown)]
    action_operator.need_typed("\n".join(lines) + "\nType the project id to repair: ", args.project)
    return {"unknown": action_repair.repair(ledger, args.project, basis=basis, expected=shown.unknown,
                                            now=datetime.now(timezone.utc)).unknown}


def _confirm(lines: Tuple[str, ...], shown: Any, outcome: str, question: str, expected: str) -> datetime:
    """The content, then our own words again as the last thing, and no line that the terminal would wrap. Then the
    question, which only ``expected`` answers. It returns the moment just before that question."""
    encoding = getattr(sys.stderr, "encoding", None) or "utf-8"  # what it cannot say becomes a code, and that is wider
    text = "\n".join((*lines, "", *action_screen.closing(shown, outcome))).encode(encoding, "backslashreplace")
    folded = action_screen.fold(text.decode(encoding).split("\n"), action_operator.columns())
    asked_at = datetime.now(timezone.utc)
    action_operator.need_typed("\n".join((*folded, question)), expected)
    return asked_at


def _resolve(args: argparse.Namespace) -> Mapping[str, Any]:
    """The gate comes before the first read, and only what the operator saw is ended. No switch is read."""
    action_resolve.asked(args.proposal_id, args.outcome, args.reason, args.final_sha256)
    root, state_dir = _project_root(args.project), state_dir_for(args.project)
    action_operator.need_operator()
    ledger = state_dir / "action_proposals.ndjson"
    shown = action_resolve.plan(ledger, args.project, args.proposal_id, outcome=args.outcome, now=datetime.now(timezone.utc))
    if shown.state != args.outcome:  # else it ended this way already, and ``plan`` refused every other end
        row = action_classes.load().actions.get(shown.offered["action"])  # None shows no content; closed is no reason
        lines = action_screen.screen(
            action_settings.read(args.project, state_dir).content_dir, shown, row=row, project_id=args.project,
            project_root=root, boundary=content_class.load_boundary())
        _confirm(lines, shown, args.outcome, _WHOLE_ID, args.proposal_id)
    return dataclasses.asdict(action_resolve.resolve(
        ledger, args.project, args.proposal_id, outcome=args.outcome, reason=args.reason,
        final_sha256=args.final_sha256, shown=shown, now=datetime.now(timezone.utc)))


def _by_operator(args: argparse.Namespace, decision: Optional[str], follow_up: Optional[str] = None) -> Mapping[str, Any]:
    """The order of ``resolve``: the arguments, the project, the gate, and only then the first read."""
    action_decide.asked(args.proposal_id, decision, args.reason, follow_up)
    root, state_dir = _project_root(args.project), state_dir_for(args.project)
    action_operator.need_operator()
    ledger, shown_at = state_dir / "action_proposals.ndjson", datetime.now(timezone.utc)
    shown = action_decide.plan(ledger, args.project, args.proposal_id, decision=decision, follow_up=follow_up, now=shown_at)
    outcome = "approved" if decision == "approve" else "rejected"
    if (shown.state, shown.follow_up) != (outcome, follow_up):  # else the same again: no question, no content
        question, expected = _WHOLE_ID, args.proposal_id
        if decision != "withdraw" and shown.state != outcome:  # a second choice may come after the content is gone
            expected = shown.offered["content_sha256"][:8]
            question = f"content_sha256 starts with: {expected}\nType these 8 characters: "
        lines = action_decide.screen(
            shown, decision=decision, folder=action_settings.read(args.project, state_dir).content_dir,
            project_id=args.project, project_root=root, boundary=content_class.load_boundary())
        words = f": {action_list.FOLLOW_UP[follow_up]}" if follow_up else ""
        shown_at = _confirm(lines, shown, outcome + words, question, expected)
    return dataclasses.asdict(action_decide.decide(
        ledger, args.project, args.proposal_id, decision=decision, reason=args.reason, follow_up=follow_up,
        shown=shown, shown_at=shown_at, now=datetime.now(timezone.utc)))


def _decide(args: argparse.Namespace) -> Mapping[str, Any]:
    # Both together are no choice. A field of ``args``, so that ``_to_open`` knows its refusal as one of a flag.
    args.follow_up = " and ".join(name for name in action_list.FOLLOW_UP if getattr(args, name)) or None
    return _by_operator(args, None if args.decision == "withdraw" else args.decision, args.follow_up)  # None is refused


def _withdraw(args: argparse.Namespace) -> Mapping[str, Any]:
    return _by_operator(args, "withdraw")


def _open_points(project_id: str, wait_s: float, revisions: bool = False) -> Tuple[str, ...]:
    state_dir, now = state_dir_for(project_id), datetime.now(timezone.utc)
    return action_point.open_missing(project_id, state_dir=state_dir, now=now, wait_s=wait_s, revisions=revisions)


def _sweep(args: argparse.Namespace) -> Mapping[str, Any]:
    """For a timer: no terminal, no operator and no switch. It opens the points before its answer, so a fault is seen;
    it alone also opens those of a new version that is due (ADR-123 decision 7)."""
    _project_root(args.project)
    swept = action_resolve.sweep(state_dir_for(args.project) / "action_proposals.ndjson", args.project,
                                 now=datetime.now(timezone.utc))
    try:
        return {**dataclasses.asdict(swept), "points": _open_points(args.project, SWEEP_WAIT_S, True)}
    except ActionRefused as error:  # its code would say that nothing was done, and the lines of the sweep stand
        raise RuntimeError("the points are not opened") from error


def _proof_check(args: argparse.Namespace) -> Mapping[str, Any]:
    """For a job of the project: no terminal, no operator and no switch (ADR-123 decision 13)."""
    _project_root(args.project)
    line: List[Mapping[str, Any]] = []
    repeated = action_proof.check(_stdin(parse=action_proof.parse), project_id=args.project, stands=line,
                                  state_dir=state_dir_for(args.project), now=datetime.now(timezone.utc))
    return {"day": line[0]["day"], "box": line[0]["box"], "repeated": repeated}


def _proof_accept(args: argparse.Namespace) -> Mapping[str, Any]:
    """The order of ``decide``: the arguments, the project, the gate, and only then the first read. No switch is read."""
    action_proof.asked(args.day, args.reason)
    _project_root(args.project)
    action_operator.need_operator()
    state_dir, shown = state_dir_for(args.project), ()
    found = action_proof.plan(args.project, state_dir=state_dir, day=args.day, now=datetime.now(timezone.utc))
    if found["accepted"] is None:  # else no question, and ``shown`` stays empty, so that nothing can be written
        shown = found["reasons"]
        action_operator.need_typed("\n".join((
            f"Day {args.day} of {args.project} is broken:", *(f"  {one}" for one in shown),
            "An accepted day stays broken. It no longer ends the run, and it does not count.",
            "Type the project id to accept this day: ")), args.project)
    return {"day": args.day, "repeated": action_proof.accept(args.project, state_dir=state_dir, day=args.day,
                                                             reason=args.reason, shown=shown, now=datetime.now(timezone.utc))}


def _proof(args: argparse.Namespace) -> Mapping[str, Any]:
    _project_root(args.project)
    return action_proof.report(args.project, state_dir=state_dir_for(args.project), first=getattr(args, "from"),
                               last=args.to, now=datetime.now(timezone.utc))


def _list(args: argparse.Namespace) -> Mapping[str, Any]:
    return action_list.answer(args.project, closed=args.closed, now=datetime.now(timezone.utc))  # None is --all


def _revisions(args: argparse.Namespace) -> Mapping[str, Any]:
    """For the producer: no terminal, no operator and no switch, and nothing is written."""
    root, state_dir = _project_root(args.project), state_dir_for(args.project)
    return action_revisions.answer(args.project, state_dir=state_dir, project_root=root, provider=args.provider,
                                   boundary=content_class.load_boundary(), now=datetime.now(timezone.utc))


def _probe(args: argparse.Namespace) -> Mapping[str, Any]:
    """For a timer: no terminal and no operator. Without ``--observed`` stdin is not touched. With it None never reaches
    ``run``, which reads None as a run without the observed half."""
    root, state_dir = _project_root(args.project), state_dir_for(args.project)
    observed = _stdin("observed_invalid") if args.observed else None
    return action_probe.run(observed, project_id=args.project, project_root=root, state_dir=state_dir,
                            trigger=args.trigger, now=datetime.now(timezone.utc))


def _classes(args: argparse.Namespace) -> Mapping[str, Any]:
    """The register alone, with the field names of its file: no project, store, terminal or operator."""
    found = action_classes.load()
    actions = [{("class" if name == "action_class" else name): value for name, value in dataclasses.asdict(row).items()}
               for row in found.actions.values()]
    return {"register": {"classes": dict(found.classes), "actions": actions, "outside": found.outside},
            "register_version": found.version, "register_sha256": found.sha256}


# name: what gives the answer, whether ``main`` opens the missing points after it (each command that writes, but ``sweep``
# does it itself), the help line, the required words and flags, and groups of flags that exclude each other
_VALUED = ("--project", "--observed-account", "--final-sha256", "--reason")  # the other flags in a group are switches
_COMMANDS = {"classes": (_classes, False, "which actions exist, with the class and gate of each", ()),
             "offer": (_offer, True, "offer the action on stdin; the same offer again changes nothing", ("--project",)),
             "claim": (_claim, True, "claim an approved proposal once, with its content on stdin; act only on exit 0",
                       ("proposal_id", "--project"), ("--observed-account",)),
             "result": (_result, True, "say what became of a claim, on stdin; exit 0 is a written line, so read the state",
                        ("proposal_id", "--project", "--claim", "--outcome")),
             "list": (_list, False, "what stands in the box now", (), ("--project", "--all"), ("--closed",)),
             "revisions": (_revisions, False, "what the producer must make again, with the words that it may have", ("--project", "--provider")),
             "resolve": (_resolve, True, "say how a proposal ended; only the operator, at a terminal",
                         ("proposal_id", "--project", "--outcome", "--reason"), ("--final-sha256",)),
             "decide": (_decide, True, "approve or reject what the screen shows; only the operator, at a terminal",
                        ("proposal_id", "--project", "--decision"), ("--reason",), ("--revise",), ("--drop",)),
             "withdraw": (_withdraw, True, "take a proposal or its approval back; only the operator, at a terminal",
                          ("proposal_id", "--project", "--reason")),
             "sweep": (_sweep, False, "close what has passed its time; for a timer", ("--project",)),
             "proof-check": (_proof_check, True, "the daily check of yesterday on stdin: did the process run, and its items",
                             ("--project",)),
             "proof-accept": (_proof_accept, True, "accept one broken day, so that the run goes on; only the operator, at a terminal",
                              ("--project", "--day", "--reason")),
             "proof": (_proof, False, "per chain who decided and whether a person had to help; both dates count", ("--project", "--from", "--to")),
             "repair": (_repair, True, "repair a damaged ledger; only the operator, at a terminal", ("--project",),
                        ("--restored", "--clock"), ("--probe",)),
             "probe": (_probe, False, "test the box with made-up content; for a timer: 0 passed, 3 partial, 4 failed",
                       ("--project", "--trigger"), ("--observed",))}  # its ledger is not the box, so it opens no point


def _parser() -> _Parser:
    parser = _Parser(prog="vnx action", allow_abbrev=False)
    commands = parser.add_subparsers(required=True)
    for name, (run, opens, text, flags, *switches) in _COMMANDS.items():
        command = commands.add_parser(name, help=text, allow_abbrev=False)
        command.set_defaults(run=run, opens=opens)
        for flag in flags:
            command.add_argument(flag, **({"required": True} if flag.startswith("--") else {}))  # a word always is
        for together in switches:
            group = command.add_mutually_exclusive_group(required="--project" in together)  # then one of them is needed
            for flag in together:
                group.add_argument(flag, action="store" if flag in _VALUED else "store_true",
                                   help=action_list.FOLLOW_UP.get(flag[2:]))
        command.add_argument("--json", action="store_true", help="accepted; the answer is always JSON")
    return parser


def _tell(text: str) -> None:
    """One line on stderr, without a buffer: a closed stderr changes neither the answer nor the exit code."""
    with contextlib.suppress(OSError, ValueError, AttributeError):
        os.write(sys.stderr.fileno(), f"vnx action: {text}\n".encode())


def _to_open(args: Optional[argparse.Namespace], code: str = "", field: Optional[str] = None) -> Optional[str]:
    """The project whose missing points are opened after the answer, also after a refusal. None for a command without
    them, for the ledger of the probe, and for a call that stopped at a flag, at its project or at the operator gate."""
    if args is None or not args.opens or getattr(args, "probe", False):
        return None
    flag = code == "input_invalid" and field is not None and hasattr(args, field)  # else the fault stood in stdin
    return None if flag or code in ("project_unknown", "actor_not_operator") else args.project


def _head(argv: Optional[List[str]]) -> Dict[str, Any]:
    """What every answer starts with. It is read from the words, because wrong flags leave nothing else to read."""
    words = (word for word in (sys.argv[1:] if argv is None else argv) if not word.startswith("-"))
    return {"contract": CONTRACT, **({"probe_form": action_probe._FORM} if next(words, None) == "probe" else {})}


def _answer(argv: Optional[List[str]]) -> Tuple[int, Dict[str, Any], Optional[str]]:
    """The one place that turns a result, a refusal or an error into an exit code and an answer; the last is ``_to_open``."""
    args, head = None, _head(argv)
    try:
        args = _parser().parse_args(argv)
        answer = {**head, "ok": True, **args.run(args)}  # only ``list`` says ok false, with a code
        done = RUN_EXIT[answer["result"]] if "probe_form" in head else 0  # another word is an error, never 0
        return done if answer["ok"] else exit_code(answer["code"]), answer, _to_open(args)
    except ActionRefused as error:
        extra = {name: value for name in ("field", "pattern") if (value := getattr(error, name, None)) is not None}
        code, detail = error.code, masked(str(error))
    except Exception as error:  # the type only: its text can hold content or a path
        extra, code, detail = {}, "internal_error", type(error).__name__
        _tell(detail)
    return (exit_code(code), {**head, "ok": False, "code": code, "detail": detail, **extra},
            _to_open(args, code, extra.get("field")))


def main(argv: Optional[List[str]] = None) -> int:
    code, answer, project = _answer(argv)
    line = (json.dumps(answer, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
    try:  # without a buffer, so nothing is left to fail when Python stops
        while line:
            line = line[os.write(sys.stdout.fileno(), line):]
    except (OSError, ValueError, AttributeError):  # a closed stdout is None
        code = 1
    if project is not None:  # only now: the caller has its answer, and soon its exit code, also when the inbox is held
        try:
            _open_points(project, ANSWERED_WAIT_S)
        except (Exception, KeyboardInterrupt) as error:  # the line in the ledger stands, so the exit code does too
            _tell(f"the points in the inbox are not opened: {type(error).__name__}")
    return code


if __name__ == "__main__":
    sys.exit(main())
