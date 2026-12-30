#!/usr/bin/env python3
"""vnx msg send | inbox | ack | update | show | status | listen | release | sweep (ADR-115).
Exit 0 done, 1 unexpected, 2 wrong arguments, 3 refused (reason code first on stderr), 4 ledger not written,
5 ledger unreadable or status found an error, 6 disabled or sweep_stale, 69 module of the subcommand absent."""
from __future__ import annotations

import argparse
import dataclasses
import importlib
import json
import logging
import logging.handlers
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))

import agent_messages as am

_HELP = {"--ref": f"path, PR or decision id, at most {am.REF_MAX} bytes",
         "--note": f"text for the sender, at most {am.NOTE_MAX} bytes",
         "--runner": f"name of the scheduled runner, at most {am.RUNNER_MAX} bytes"}


class ModuleAbsent(Exception):
    pass


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="vnx msg", allow_abbrev=False)
    sub = parser.add_subparsers(dest="cmd", required=True)

    def command(name: str, run, text: str, *flags: str, message: bool = False) -> argparse.ArgumentParser:
        cmd = sub.add_parser(name, help=text, allow_abbrev=False)  # a part of a flag is an unknown flag
        cmd.set_defaults(run=run)
        cmd.add_argument("--json", action="store_true")
        if message:
            cmd.add_argument("message_id")
        for flag in flags:
            cmd.add_argument(flag, help=_HELP.get(flag))
        return cmd

    send = command("send", _send, "write one message, then ring", "--ref", "--reply-to")
    send.add_argument("--to", required=True, help="<project>/<role>")
    send.add_argument("--kind", required=True, choices=("request", "blocker", "info"))
    send.add_argument("--class", dest="data_class", required=True, choices=("public", "own", "client", "private"))
    send.add_argument("--key", required=True, help=f"idempotency key, at most {am.KEY_MAX} bytes; the same key and content is the same message")
    body = send.add_mutually_exclusive_group(required=True)
    body.add_argument("--body", help=f"the text, at most {am.BODY_MAX} bytes")
    body.add_argument("--body-file", help=f"a file, or - for stdin; at most {am.BODY_MAX} bytes")
    command("inbox", _inbox, "everything of this role that still waits")
    command("ack", _ack, "take a message, or confirm the outcome of your own", message=True)
    update = command("update", _update, "set waiting, done or declined; new only out of unknown", "--note", "--decision",
                     message=True)
    update.add_argument("--state", required=True, choices=("waiting", "done", "declined", "new"))
    command("show", _show, "one message with its history", message=True)
    command("status", _status, "counts, errors and unfinished messages, without text")
    command("listen", _listen, "hold the role of this directory", "--run-id")
    command("release", _release, "give the role back", "--role", "--decision")
    command("sweep", _sweep, "ring again and report what was left lying", "--runner")
    return parser


def _module(name: str):
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name == name:
            raise ModuleAbsent(name) from exc
        raise


def _safe(text: object) -> str:
    """Another agent's text for a terminal: no control characters, every line marked."""
    shown = "".join(c if c == "\n" or c.isprintable() else c.encode("unicode_escape").decode() for c in str(text))
    return "\n".join("    | " + line for line in shown.split("\n"))


def _text(item: dict) -> str:
    if "reason" in item:
        return f"{item['message_id']} from {item['from_role']}: withheld, {item['reason']}"
    head = (f"{item['message_id']} {item['kind']} [{item['data_class']}] {item['state']} "
            f"{item['from_role']} -> {item['to_role']} {item['ts']}")
    lines = [head, f"  {item['notice']}:"] + [_safe(item[n]) for n in ("body", "ref") if item[n]]
    for step in item["history"]:
        lines.append(f"  {step['ts']} {step['from']} -> {step['to']} by {step['by_role']}")
        lines += [_safe(step["note"])] if step["note"] else []
    if item["outcomes_unseen"]:
        lines.append(f"  outcome not confirmed yet: vnx msg ack {item['message_id']}")
    return "\n".join(lines)


def _out(args, data, text: str) -> int:
    print(json.dumps(data, ensure_ascii=True, indent=2, default=dict) if args.json else text)
    return 0


def _body(args) -> str:
    if args.body_file is None:
        return args.body
    try:
        raw = sys.stdin.buffer.read() if args.body_file == "-" else Path(args.body_file).read_bytes()
        return raw.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        print(f"vnx msg send: --body-file cannot be read as UTF-8 text ({type(exc).__name__})", file=sys.stderr)
        raise SystemExit(2) from exc


def _done(args, message) -> int:
    return _out(args, {"message_id": message.message_id, "state": message.state}, f"{message.message_id} {message.state}")


def _send(args, now) -> int:
    body = _body(args)
    am.require_enabled()
    return _done(args, am.send(am.msg_dir(), cwd=Path.cwd(), to_role=args.to, kind=args.kind, data_class=args.data_class,
                               body=body, ref=args.ref, reply_to=args.reply_to, now=now, **{"idempotency_key": args.key}))


def _ack(args, now) -> int:
    am.require_enabled()
    return _done(args, am.ack(am.msg_dir(), args.message_id, cwd=Path.cwd(), now=now))


def _update(args, now) -> int:
    am.require_enabled()
    return _done(args, am.update(am.msg_dir(), args.message_id, cwd=Path.cwd(), state=args.state, note=args.note,
                                 decision=args.decision, now=now))


def _inbox(args, now) -> int:
    items = am.inbox(am.msg_dir(), cwd=Path.cwd())
    return _out(args, items, "\n\n".join(_text(i) for i in items) or "no messages")


def _show(args, now) -> int:
    item = am.show(am.msg_dir(), args.message_id, cwd=Path.cwd())
    return _out(args, item, _text(item))


def _status(args, now) -> int:
    directory = am.msg_dir()
    try:
        data = am.status(directory, now=now)
    except am.LedgerUnreadable:
        if args.json:  # ``null``, so nobody takes an unreadable ledger for an empty box
            error = {"line": None, "message_id": None, "reason": "ledger_unreadable"}
            _out(args, dict(errors=[error], counts=None, messages=None, listeners={}, open_by_role=None, enabled=am.enabled_setting(),
                            sendmessage_refused_24h=am.refused_last_24h(directory, now)), "")
        raise  # exit 5 with the cause on stderr
    lines = [" ".join(f"{state}={n}" for state, n in data["counts"].items())]
    lines += [f"{m['message_id']} {m['state']} {m['kind']} {m['from_role']} -> {m['to_role']} age={m['age_s']}s"
              for m in data["messages"]]
    lines.append("messages are " + {True: "on", False: "off", None: "unknown"}[data["enabled"]])
    lines += [f"{role} {value}" for role, value in data["listeners"].items()]
    refused = data["sendmessage_refused_24h"]
    lines.append(f"sendmessage_refused_24h={'unknown' if refused is None else refused}")
    _out(args, data, "\n".join(lines))
    for error in data["errors"]:
        where = f"line {error['line']}: " if error["line"] else ""
        print(f"error: {where}{error['reason']} {error['message_id'] or ''}".rstrip(), file=sys.stderr)
    return 5 if data["errors"] else 0


def _listen(args, now) -> int:
    roles = _module("agent_message_roles")
    am.require_enabled()
    directory = am.msg_dir()
    with am._refusals(directory, "listen", Path.cwd(), now):  # a stale sweep gets its ``refused`` line, as with ``send``
        am.open_gate(directory, now=now)
    listener, unknown = roles.listen(directory, cwd=Path.cwd(), run_id=args.run_id, now=now)
    am.notify(directory, unknown, now=now)
    return _out(args, {"listener": dataclasses.asdict(listener), "unknown": list(unknown)},
                f"{listener.role} generation {listener.generation}" + "".join(f"\nunknown now: {i}" for i in unknown))


def _release(args, now) -> int:
    roles, directory = _module("agent_message_roles"), am.msg_dir()
    unknown = roles.release(directory, cwd=Path.cwd(), role=args.role, decision=args.decision, now=now)
    am.notify(directory, unknown, now=now)
    return _out(args, {"unknown": list(unknown)}, "released" + "".join(f"\nunknown now: {i}" for i in unknown))


def _step(name: str, now) -> int:
    """The agent turns (ADR-121) or the standstill alarm. A failure is one masked line, after the text of the messages."""
    try:
        if name == "standstill":
            return _module("standstill_alarm").run(am.msg_dir(), now=now)
        turns = _module("agent_turn_sweep")
        if turns.enabled():
            turns.run(_module("agent_turns").turns_dir(), now=now)
        return 0
    except Exception as exc:
        try:
            shown = " ".join(_module("secret_patterns").mask(f"{type(exc).__name__}: {exc}").split())
        except Exception:  # vnx-silent-except: the text is not shown; the line and the exit code stay
            shown = "not shown"
        logging.getLogger(__name__).error("%s not read: %s", name, shown)
        return 1


def _sweep(args, now) -> int:
    try:
        code = _sweep_messages(args, now)
    except Exception:
        _step("agent turns", now), _step("standstill", now)
        raise  # the exit code and the text of the messages stay as they are
    return max(_step("agent turns", now), _step("standstill", now)) or code


def _sweep_messages(args, now) -> int:
    result = _module("agent_message_sweep").sweep(am.msg_dir(), runner=args.runner, now=now)
    _out(args, result, f"rung={result['rung']} reported={result['reported']} errors={len(result['errors'])}")
    for error in result["errors"]:
        print(f"error: {error}", file=sys.stderr)
    return 1 if result["errors"] else 0


def main(argv=None) -> int:
    """Run one command. A log line waits until the end: the first word on stderr is the reason code."""
    args = _parser().parse_args(argv)
    late = logging.handlers.MemoryHandler(10000, logging.CRITICAL + 1, logging.StreamHandler(sys.stderr))
    logging.getLogger().addHandler(late)
    try:
        return _run(args)
    finally:
        logging.getLogger().removeHandler(late)
        late.close()


def _run(args) -> int:
    try:
        return args.run(args, datetime.now(timezone.utc))
    except am.Refused as exc:
        print(exc, file=sys.stderr)
        return 6 if exc.code in ("disabled", "sweep_stale") else 3
    except am.LedgerUnwritable as exc:
        print(f"ledger not written: {exc}", file=sys.stderr)
        return 4
    except am.LedgerUnreadable as exc:
        print(f"ledger unreadable: {exc}", file=sys.stderr)
        return 5
    except ModuleAbsent as exc:
        print(f"vnx msg {args.cmd}: module {exc} is not installed", file=sys.stderr)
        return 69
    except Exception as exc:
        print(f"unexpected error, nothing may be assumed: {type(exc).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
