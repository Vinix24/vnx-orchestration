#!/usr/bin/env python3
"""vnx action offer (ADR-118 decision 12): the approval box for a program, contract ``vnx-action/1``.

Every answer is one JSON object on stdout, a refusal and an error too. A new command: a function and a row below."""
from __future__ import annotations

import argparse
import contextlib
import dataclasses
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, NoReturn, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))

import action_content
import action_offer
from action_classes import ActionRefused, exit_code
from action_output import masked
from agent_message_roles import load_roles, role_for
from forge_project_target import project_checkout_path
from operator_queue import state_dir_for
from vnx_ids import PROJECT_ID_RE

CONTRACT, MAX_STDIN = "vnx-action/1", 1024 * 1024


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:  # the message repeats what was typed, so it is left out
        raise ActionRefused("input_invalid")


def _project_root(project_id: str) -> Path:
    """The checkout of a registered project; the folder of the caller does not decide it."""
    root = project_checkout_path(project_id) if PROJECT_ID_RE.fullmatch(project_id) else None
    if root is None or not root.is_absolute():
        raise ActionRefused("project_unknown")
    return root


def _stdin() -> Dict[str, Any]:
    """The one JSON object on stdin. A terminal is refused, so the command never waits for a person."""
    try:
        data = b"" if sys.stdin.isatty() else sys.stdin.buffer.read(MAX_STDIN + 1)
        if len(data) <= MAX_STDIN:
            return action_content.parse(data)
    except (ActionRefused, OSError, ValueError, AttributeError):  # a closed stdin is None
        pass  # vnx-silent-except: refused on the next line, outside the except
    raise ActionRefused("input_invalid", "stdin")


def _role() -> Optional[str]:
    try:
        return role_for(Path.cwd(), load_roles()).role
    except Exception:  # vnx-silent-except: the role decides nothing, and null in the ledger says that it is not known
        return None


def _offer(args: argparse.Namespace) -> Mapping[str, Any]:
    root, state_dir = _project_root(args.project), state_dir_for(args.project)
    return dataclasses.asdict(action_offer.offer(_stdin(), project_id=args.project, project_root=root,
                                                 state_dir=state_dir, role=_role(), now=datetime.now(timezone.utc)))


# name: what gives the answer, the help line and the required flags
_COMMANDS = {"offer": (_offer, "offer the action on stdin; the same offer again changes nothing", ("--project",))}


def _parser() -> _Parser:
    parser = _Parser(prog="vnx action", allow_abbrev=False)
    commands = parser.add_subparsers(required=True)
    for name, (run, text, flags) in _COMMANDS.items():
        command = commands.add_parser(name, help=text, allow_abbrev=False)
        command.set_defaults(run=run)
        for flag in flags:
            command.add_argument(flag, required=True)
        command.add_argument("--json", action="store_true", help="accepted; the answer is always JSON")
    return parser


def _answer(argv: Optional[List[str]]) -> Tuple[int, Dict[str, Any]]:
    """The one place that turns a result, a refusal or an error into an exit code and an answer."""
    try:
        args = _parser().parse_args(argv)
        return 0, {"contract": CONTRACT, "ok": True, **args.run(args)}
    except ActionRefused as error:
        extra = {name: value for name in ("field", "pattern") if (value := getattr(error, name, None)) is not None}
        code, detail = error.code, masked(str(error))
    except Exception as error:  # the type only: its text can hold content or a path
        extra, code, detail = {}, "internal_error", type(error).__name__
        with contextlib.suppress(OSError):  # a closed stderr does not take the answer away
            print(f"vnx action: {detail}", file=sys.stderr, flush=True)
    return exit_code(code), {"contract": CONTRACT, "ok": False, "code": code, "detail": detail, **extra}


def main(argv: Optional[List[str]] = None) -> int:
    code, answer = _answer(argv)
    line = (json.dumps(answer, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
    try:  # without a buffer, so nothing is left to fail when Python stops
        while line:
            line = line[os.write(sys.stdout.fileno(), line):]
        return code
    except (OSError, ValueError, AttributeError):  # a closed stdout is None
        return 1


if __name__ == "__main__":
    sys.exit(main())
