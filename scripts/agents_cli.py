#!/usr/bin/env python3
"""vnx agents [show|seen <agent>] [--json]: reads the turns ledger (ADR-121). Exit codes: docs/EXIT_CODES.md.
No text of a question or an answer is written anywhere: it goes to a terminal or nowhere."""
from __future__ import annotations

import argparse
import dataclasses
import importlib.util
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))

import agent_turn_sweep as sweep
import agent_turns as at
import content_class as cc
import secret_patterns
from ndjson_io import NdjsonCorruptionError
from operator_queue import read_inbox_summary, state_dir_for
from session_state_freshness import T0_STATE_STALE_AFTER_HOURS

SHOWN_ORIGINS = ("typed", "unknown")
STALE_AFTER, CUT, WAIT_S = timedelta(minutes=15), 120, 5
NO_TERMINAL, RESTRICTED = "not shown (no terminal)", "not shown (restricted folder)"
_OPAQUE = re.compile(r"[a-z0-9][a-z0-9-]{0,30}")
_when = datetime.fromisoformat


class Stop(Exception):
    def __init__(self, code: int, text: str) -> None:
        super().__init__(text)
        self.code = code


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):
        raise Stop(2, message)


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="vnx agents", allow_abbrev=False)
    parser.add_argument("--json", action="store_true", help="the overview without any text")
    sub = parser.add_subparsers(dest="cmd")
    show = sub.add_parser("show", help="the last turns of one agent", allow_abbrev=False)
    show.add_argument("agent")
    show.add_argument("--last", type=int, default=3)
    sub.add_parser("seen", help="mark the unread answers as read", allow_abbrev=False).add_argument("agent")
    return parser


def _masked(text: str) -> str:
    try:
        return secret_patterns.mask(text)
    except Exception:  # vnx-silent-except: what cannot be masked is not shown, and the reader sees that
        return "not shown"


def _screen(text: str, cut: int = None) -> str:
    """The one way of a text to the screen: escape, mask, cut, mark."""
    text = "".join(c if c == "\n" or c.isprintable() else c.encode("unicode_escape").decode() for c in text)
    return "\n".join("    | " + line for line in _masked(text)[:cut].split("\n"))


def _name(turn: at.Turn) -> str:
    return turn.agent or at.NO_ROLE


def _shown(fold: at.Fold, agent: str) -> list:
    turns = [t for t in fold.turns.values() if _name(t) == agent and t.origin in SHOWN_ORIGINS]
    return sorted(turns, **{"key": lambda t: _when(t.asked_at)})


def _unread(fold: at.Fold) -> dict:
    """agent -> its shown answers that nobody read. ``is_read`` gets the turns of the one session it looks at."""
    sessions, found = {}, {}
    for key, turn in fold.turns.items():
        sessions.setdefault(key[:2], {})[key] = turn
    for turns in sessions.values():
        own = dataclasses.replace(fold, turns=turns)
        for turn in turns.values():
            if turn.origin in SHOWN_ORIGINS and turn.answer_ref is not None and not at.is_read(own, turn):
                found.setdefault(_name(turn), []).append(turn)
    return {agent: sorted(turns, **{"key": lambda t: _when(t.answered_at)}) for agent, turns in found.items()}


def _adapters() -> dict:
    """harness -> its adapter, for those that are installed."""
    modules = {name: importlib.import_module(name) for name in sweep.ADAPTERS if importlib.util.find_spec(name)}
    return {getattr(module, "HARNESS", name): module for name, module in modules.items()}


def _restricted(fold: at.Fold, agent: str, adapters: dict) -> bool:
    """Whether a session of this agent runs in a folder of which no text is shown. What is not known restricts."""
    try:
        boundary = cc.load_boundary()
        if boundary.file_state != "good":
            return boundary.file_state != "missing"
        files = {(t.harness, t.question_ref.file) for t in fold.turns.values() if _name(t) == agent}
        for harness, file in sorted(files):
            find = getattr(adapters.get(harness), "session_folder", None)
            folder = find(Path(file)) if find else None
            if folder is None:
                return True
            origin = cc.classify_path(folder, boundary, quiet=True)
            if origin.cls in (cc.CLIENT, cc.PERSONAL) or origin.source == cc.SRC_MARKER_UNREADABLE:
                return True
    except Exception:  # vnx-silent-except: a folder that cannot be judged is restricted, and the reader sees that
        return True
    return False


def _texts(wanted: list, adapters: dict) -> dict:
    """(harness, ref) -> (text, None), or (None, why there is none). Every file is read once."""
    files, found = {}, {}
    for harness, ref in wanted:
        if hasattr(adapters.get(harness), "line_text"):
            files.setdefault(ref.file, []).append((harness, ref))
        else:
            found[(harness, ref)] = (None, "not shown")
    for file, refs in files.items():
        last, lines = max(ref.line for _harness, ref in refs), {}
        numbers = {ref.line for _harness, ref in refs}
        why = "changed"
        try:
            for position, raw in at.read_lines(Path(file), None):
                if position.line in numbers:
                    lines[position.line] = (position.last_line_sha256, raw)
                if position.line >= last:
                    break
        except at.NotRead as exc:
            why, lines = "gone" if exc.code == "file_gone" else exc.code, {}
        for harness, ref in refs:
            digest, raw = lines.get(ref.line, (None, b""))
            text = adapters[harness].line_text(raw) if digest == ref.sha256 else None
            missing = "not shown" if digest == ref.sha256 else why
            found[(harness, ref)] = (text, None if text is not None else missing)
    return found


def _printed(entry: tuple, cut: int = None) -> str:
    text, why = entry
    return _screen(text, cut) if why is None else f"    | {why}"


def _live_work(project: str, now: datetime) -> tuple:
    try:
        index = json.loads((state_dir_for(project) / "t0_index.json").read_bytes())
        if not str(index["schema"]).startswith("t0_index/1."):
            return None, "live_work_unreadable"
        if now - _when(index["timestamp"]) > timedelta(hours=T0_STATE_STALE_AFTER_HOURS):
            return None, "live_work_stale"
        if "live_work" not in index:
            return None, "live_work_absent"
        work = index["live_work"]
        counts = [work["counts"][n] for n in ("live", "starting", "unmeasured")]
        if work["available"] is not True or any(type(c) is not int or c < 0 for c in counts) or counts[2] != 0:
            return None, "live_work_unreadable"
        return counts[0] + counts[1], None
    except FileNotFoundError:
        return None, "live_work_absent"
    except (OSError, ValueError, KeyError, TypeError, RecursionError):  # vnx-silent-except: the code says it
        return None, "live_work_unreadable"


def _open_points(project: str) -> tuple:
    try:
        got = read_inbox_summary(project)
    except (OSError, ValueError):  # vnx-silent-except: the code says it
        return None, "inbox_unreadable"
    summary = got["summary"]
    if got["freshness"] == "missing":
        return None, "inbox_absent"
    if summary is None or summary["status"] != "ok":
        return None, "inbox_unreadable"
    return (summary["open_total"], None) if got["freshness"] == "current" else (None, "inbox_stale")


def _entry(fold: at.Fold, agent: str, unread: list, now: datetime) -> dict:
    """One agent of the overview: a fixed list of fields, none of them a text."""
    turns = _shown(fold, agent)
    newest = turns[-1] if turns else None
    project = next((t.project_id for t in reversed(list(fold.turns.values()))
                    if _name(t) == agent and t.project_id), None)
    live, live_why = _live_work(project, now) if project else (None, None)
    points, points_why = _open_points(project) if project else (None, None)
    return {"name": agent, "state": newest.state if newest else "unknown",
            "asked_at": newest and newest.asked_at, "answered_at": newest and newest.answered_at,
            "unread": len(unread), "last_read": fold.last_read.get(agent), "not_read": fold.not_read.get(agent),
            "live_dispatches": live, "live_work_not_read": live_why,
            "open_points": points, "inbox_not_read": points_why}


def _order(entry: dict, unread: list) -> tuple:
    state = entry["state"]
    group = (0 if state == "waiting_for_operator" else 1 if unread else 2 if state == "busy"
             else 3 if state == "unknown" else 4)
    since = unread[0].answered_at if group == 1 else entry["answered_at"] or entry["asked_at"]
    return group, _when(since).timestamp() if since else float("inf"), entry["name"]


def _overview(fold: at.Fold, now: datetime) -> dict:
    unread = _unread(fold)
    entries = [_entry(fold, agent, unread.get(agent, []), now) for agent in _agents(fold)]
    try:
        enabled = sweep.enabled()
    except OSError:  # vnx-silent-except: null, and the overview says that it is not known
        enabled = None
    return {"schema": "agents_overview/1", "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "last_sweep": fold.last_sweep, "enabled": enabled, "names": None,
            "stale": fold.last_sweep is None or now - _when(fold.last_sweep) > STALE_AFTER,
            "adapters_not_read": {n: c for n, c in fold.not_read.items() if n in sweep.ADAPTERS},
            "agents": sorted(entries, **{"key": lambda e: _order(e, unread.get(e["name"], []))})}


def _names(agents: set) -> tuple:
    """(what the names file says, how each agent goes out). Without a valid file every agent is ``unnamed``."""
    try:
        data = json.loads((Path.home() / ".vnx" / "agent_names.json").read_bytes())
        own, opaque = data["own"], data["opaque"]
        form = isinstance(own, list) and isinstance(opaque, dict) and all(isinstance(n, str) for n in own)
        if not form or set(data) != {"version", "own", "opaque"} or type(data["version"]) is not int \
                or data["version"] != 1:
            raise ValueError("form or version")
        taken = {part for name in (*agents, *own, *opaque) for part in (name, *name.split("/"))}
        given = list(opaque.values())
        fit = all(isinstance(v, str) and _OPAQUE.fullmatch(v) and v not in taken for v in given)
        if not fit or len(set(given)) != len(given):
            raise ValueError("opaque name")
    except FileNotFoundError:
        return "absent", {}
    except (OSError, ValueError, KeyError, TypeError, RecursionError):  # vnx-silent-except: said as invalid
        return "invalid", {}
    return "ok", {**{name: name for name in own}, **opaque}


def _as_json(overview: dict) -> None:
    status, names = _names({entry["name"] for entry in overview["agents"]})
    if status != "ok":
        print(f"vnx agents: the names file is {status}, every agent is unnamed", file=sys.stderr)
    names[at.NO_ROLE] = at.NO_ROLE
    out = [{**entry, "name": names.get(entry["name"], "unnamed")} for entry in overview["agents"]]
    print(json.dumps({**overview, "names": status, "agents": out}, indent=2, allow_nan=False))


def _head(overview: dict) -> list:
    lines = []
    if overview["last_sweep"] is None:
        lines.append("warning: there has never been a sweep")
    elif overview["stale"]:
        lines.append(f"warning: the newest sweep is older than 15 minutes ({overview['last_sweep']})")
    if overview["enabled"] is not True:
        lines.append(f"warning: the sweep is {'off' if overview['enabled'] is False else 'on or off: not known'}")
    return lines + [f"not read: {name}: {code}" for name, code in overview["adapters_not_read"].items()]


def _line(entry: dict) -> str:
    since = entry["answered_at"] or entry["asked_at"]
    state = entry["state"] + (f" since {since}" if since else "")
    line = f"{entry['name']}  {state}  unread {entry['unread']}  last read {entry['last_read'] or 'never'}"
    if entry["not_read"]:
        line += f"  not read: {entry['not_read']}"
    for label, value, why in (("running", "live_dispatches", "live_work_not_read"),
                              ("open points", "open_points", "inbox_not_read")):
        if entry[value] is not None or entry[why]:
            line += f"  {label} {entry[why] or entry[value]}"
    return line


def _print_overview(fold: at.Fold, overview: dict) -> None:
    adapters, terminal = _adapters(), sys.stdout.isatty()
    newest = {e["name"]: turns[-1] for e in overview["agents"] if (turns := _shown(fold, e["name"]))}
    closed = {agent for agent in newest if terminal and _restricted(fold, agent, adapters)}
    texts = _texts([(t.harness, t.question_ref) for a, t in newest.items() if terminal and a not in closed], adapters)
    print("\n".join(_head(overview)) or f"last sweep {overview['last_sweep']}")
    for entry in overview["agents"]:
        print(_line(entry))
        turn = newest.get(entry["name"])
        if turn is None:
            continue
        mark = "  (origin unknown)" if turn.origin == "unknown" else ""
        if not terminal or entry["name"] in closed:
            print(f"    | {RESTRICTED if terminal else NO_TERMINAL}{mark}")
        else:
            print(_printed(texts[(turn.harness, turn.question_ref)], CUT) + mark)


def _agents(fold: at.Fold) -> set:
    return {_name(t) for t in fold.turns.values()} | (set(fold.not_read) - set(sweep.ADAPTERS))


def _known(fold: at.Fold, agent: str) -> None:
    if agent not in _agents(fold):
        raise Stop(3, f"not in the ledger: {agent}")


def _show(fold: at.Fold, agent: str, last: int) -> None:
    if last < 1:
        raise Stop(2, "--last needs a number of 1 or more")
    _known(fold, agent)
    if not sys.stdout.isatty():
        raise Stop(3, "text is shown on a terminal only")
    adapters = _adapters()
    if _restricted(fold, agent, adapters):
        raise Stop(3, RESTRICTED)
    turns = _shown(fold, agent)[-last:]
    texts = _texts([(t.harness, r) for t in turns for r in (t.question_ref, t.answer_ref) if r], adapters)
    for turn in turns:
        print(f"asked {turn.asked_at}" + ("  (origin unknown)" if turn.origin == "unknown" else ""))
        print(_printed(texts[(turn.harness, turn.question_ref)]))
        if turn.answer_ref is None:
            print(f"no answer: {turn.state}")
        else:
            print(f"answered {turn.answered_at}")
            print(_printed(texts[(turn.harness, turn.answer_ref)]))
    if not turns:
        print("no turns to show")


def _seen(directory: Path, fold: at.Fold, agent: str, now: datetime) -> None:
    _known(fold, agent)
    try:
        with at.writer(directory, wait_s=WAIT_S) as held:
            unread = _unread(held.fold()).get(agent, [])
            for turn in unread:
                held.seen(turn, now=now)
    except (at.Busy, OSError) as exc:  # Busy: the lock of the ledger stayed taken
        raise Stop(4, f"not written: {type(exc).__name__}") from None
    if not unread:
        raise Stop(3, f"nothing unread: {agent}")
    for turn in unread:
        print(f"seen {agent}: asked {turn.asked_at}, answered {turn.answered_at}")


def _run(argv: list) -> None:
    args = _parser().parse_args(argv)
    if args.json and args.cmd:
        raise Stop(2, "--json belongs to the overview only")
    directory, now = at.turns_dir(), datetime.now(timezone.utc)
    try:
        fold = at.read_fold(directory)
        if args.cmd == "show":
            return _show(fold, args.agent, args.last)
        if args.cmd == "seen":
            return _seen(directory, fold, args.agent, now)
    except (NdjsonCorruptionError, OSError) as exc:
        where = f"{type(exc).__name__} {getattr(exc, 'line_number', '')}"
        raise Stop(5, f"the ledger is unreadable: {where}") from None
    overview = _overview(fold, now)
    return _as_json(overview) if args.json else _print_overview(fold, overview)


def main(argv: list = None) -> int:
    try:
        _run(sys.argv[1:] if argv is None else argv)
    except Stop as exc:
        print(f"vnx agents: {_masked(str(exc))}", file=sys.stderr)
        return exc.code
    except Exception as exc:  # the type only: a message can hold a path or a text
        print(f"vnx agents: unexpected {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
