"""``state-truth``: the nightly line of the start fields against their source, and the days in a row that were clean.

The step of ``daily`` builds the T0 state once, as a session start does, and appends what that build found to
``<state>/state_truth_days.ndjson`` (ADR-134). The command reads that file and makes none.
Exit 0 after a complete read, 1 when a line or the file cannot be read, 2 for a wrong call.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import sys
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import state_rebuild_trigger
import state_truth
from daily_metrics.collect import CollectContext
from daily_metrics.lead_time import parse_time
from daily_metrics.sources.ci_runs import append_line
from launchd_project_root import ProjectRootRefused
from project_root import resolve_central_data_dir

DAILY_STEP = 50  # the last one: a build takes minutes, and the other steps do not wait for it
LEDGER_NAME, SCHEMA = "state_truth_days.ndjson", "state_truth_day/1"
DAYS_DEFAULT, DAYS_MAX = 14, 366
_PROJECT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
# Only these two forms reach the line or the screen, so a broken result brings no path, value or secret along.
_FIELD = re.compile(r"t0_(?:index|state)(?:\.[a-z][a-z0-9_]{0,40}){1,4}")
_CODE = re.compile(r"[a-z]+(?:_[a-z]+){0,6}")
_DAY = re.compile(r'"day": ?"(\d{4}-\d\d-\d\d)"')
_BUILD_CODES = {"locked": "build_locked", "timeout": "build_time_limit"}


def register(subparsers: Any) -> None:
    parser = subparsers.add_parser("state-truth", help="days in a row that no start field was untrue")
    for option in ("--project-id", "--state-dir"):
        parser.add_argument(option, default=None)
    parser.add_argument("--days", type=int, default=DAYS_DEFAULT, help=f"1 to {DAYS_MAX}")
    parser.add_argument("--json", action="store_true")


def _build(project: str, state: Path) -> dict[str, Any]:
    """The result one new build kept in its index, or ``not_measured`` with the code of what stopped it."""
    started = datetime.now(timezone.utc)
    try:
        root = str(CollectContext(project, started.date(), started).project_root())
    except ProjectRootRefused:
        return state_truth.not_measured("project_root_unknown")
    # Every folder is named here: a folder of the caller's own session never leads the build to another store.
    env = {key: value for key, value in os.environ.items() if not re.fullmatch(r"VNX_\w+_DIR", key)}
    env.update(VNX_PROJECT_ID=project, VNX_PROJECT_ROOT=root, PROJECT_ROOT=root, VNX_DATA_DIR=str(state.parent),
               VNX_DATA_DIR_EXPLICIT="1", VNX_STATE_DIR=str(state))
    with state_rebuild_trigger.held_build(state, env=env, cwd=root) as outcome:
        if outcome not in (0, 1):  # 1: built, and the health of the project is degraded
            return state_truth.not_measured(_BUILD_CODES.get(outcome, "build_failed"))
        try:
            index = json.loads((state / "t0_index.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return state_truth.not_measured("index_unreadable")
    built = parse_time(index.get("timestamp")) if isinstance(index, dict) else None
    if built is None or built < started.replace(microsecond=0):
        return state_truth.not_measured("index_not_new")
    return state_truth.kept(index)


def _sound(line: Any) -> bool:
    """Whether ``line`` is complete and holds names, codes and counts only; asked before a write and after a read."""
    try:
        day, counts, fields = line["day"], line["counts"], line["fields"]
        if (line["schema"] != SCHEMA or date.fromisoformat(day).isoformat() != day
                or parse_time(line["checked_at"]).date().isoformat() != day):
            return False
        if line["status"] == "not_measured":
            return counts is None and fields == [] and bool(_CODE.fullmatch(line["code"]))
        named = Counter(one["result"] for one in fields)
        return (line["status"] == "measured" and line["code"] is None and set(counts) == set(state_truth.RESULTS)
                and all(type(count) is int and count >= 0 for count in counts.values()) and sum(counts.values()) > 0
                and set(named) <= set(state_truth.RESULTS[1:])
                and all(named[one] == min(counts[one], state_truth.NAMES_MAX) for one in state_truth.RESULTS[1:])
                and all(_FIELD.fullmatch(one["name"]) and _CODE.fullmatch(one["code"]) for one in fields))
    except (AttributeError, KeyError, TypeError, ValueError):  # vnx-silent-except: the caller reports the line
        return False


def _line(project: str, found: dict[str, Any]) -> dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    line = {"schema": SCHEMA, "project_id": project, "day": now[:10], "checked_at": now, "status": "not_measured",
            "code": "result_corrupt", "counts": None, "fields": []}
    if found["status"] != "measured":
        return {**line, "code": found["code"]}
    try:
        full = {**line, "status": "measured", "code": None,
                "counts": {one: found["counts"][one] for one in state_truth.RESULTS},
                "fields": [{"name": name, "result": one, "code": code} for one in state_truth.RESULTS[1:]
                           for name, code in found["names"][one].items()]}
    except (AttributeError, KeyError, TypeError):  # vnx-silent-except: the line says result_corrupt
        return line
    return full if _sound(full) else line


def _append(state: Path, line: dict[str, Any]) -> None:
    data = (json.dumps(line, allow_nan=False) + "\n").encode("utf-8")
    state.mkdir(parents=True, exist_ok=True)
    fd = os.open(state / LEDGER_NAME, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        size = os.lseek(fd, 0, os.SEEK_END)
        if size and os.pread(fd, 1, size - 1) != b"\n":
            data = b"\n" + data  # a torn line before this one stays alone
        append_line(fd, data)
    finally:
        os.close(fd)


def _daily(args: Any) -> int:
    """Never raises: the steps and the beacon after this one still have to come."""
    state = Path(args.state_dir).absolute()
    try:
        found = _build(args.project_id, state)
    except Exception as exc:  # vnx-silent-except: the line says step_failed, and that day is not clean
        print(f"state-truth: the build could not be measured ({type(exc).__name__})", file=sys.stderr)
        found = state_truth.not_measured("step_failed")
    try:
        _append(state, _line(args.project_id, found))
    except Exception as exc:  # vnx-silent-except: exit 1, and ``daily`` names this step
        print(f"error: state-truth could not write its line ({type(exc).__name__})", file=sys.stderr)
        return 1
    return 0


def _read(state: Path, project: str) -> tuple[dict[str, list[dict[str, Any]]], list[tuple[str, str, str]]]:
    """``(lines of this project per day, damage)``; a damage is ``(first day, last day, code)``.

    A damaged line that still names its day damages that day. Without one it can belong to any day from the line before
    it up to the line after it."""
    lines: dict[str, list[dict[str, Any]]] = {}
    damage: list[tuple[str, str, str]] = []
    try:
        with os.fdopen(os.open(state / LEDGER_NAME, os.O_RDONLY | os.O_NOFOLLOW), "rb") as handle:
            fcntl.flock(handle, fcntl.LOCK_SH)
            rows = handle.read().decode("utf-8", "replace").split("\n")
    except OSError as exc:  # a file that was never made is no damage: no night ran
        return {}, [] if isinstance(exc, FileNotFoundError) else [("", "9999", "file_unreadable")]
    last, lost = "", False
    for text in rows[:-1] if rows[-1] == "" else rows:
        try:
            line = json.loads(text)
        except (ValueError, RecursionError):  # vnx-silent-except: counted as damage below
            line = None
        owner = line.get("project_id") if isinstance(line, dict) else None
        if isinstance(owner, str) and owner != project:
            continue
        if owner == project and _sound(line):
            lines.setdefault(line["day"], []).append(line)
            damage += [(last, line["day"], "line_unreadable")] if lost else []
            last, lost = line["day"], False
        elif named := _DAY.findall(text):
            damage += [(day, day, "line_unreadable") for day in named]
        else:
            lost = True
    return lines, damage + ([(last, "9999", "line_unreadable")] if lost else [])


def _verdict(day: date, lines: dict[str, list[dict[str, Any]]], damage: list[tuple[str, str, str]]) -> dict[str, Any]:
    """One day. The last line counts, but an ``untrue`` of an earlier line stays."""
    name = day.isoformat()
    own = lines.get(name, [])
    untrue = {one["name"] for line in own for one in line["fields"] if one["result"] == "untrue"}
    codes = {code for first, last, code in damage if first <= name <= last}
    counts = (own[-1]["counts"] if own else None) or {}
    if own:
        codes |= {one["code"] for one in own[-1]["fields"]
                  if one["result"] == "not_measured" and one["code"] not in state_truth.QUIET_CODES}
        if not counts.get("true"):  # all moved or unmeasured: nothing was compared
            codes.add(own[-1]["code"] or "no_field_true")
    status = "untrue" if untrue else "not measured" if codes else "clean" if own else "no run"
    most = max((line["counts"]["untrue"] for line in own if line["counts"]), default=0)
    return {"day": name, "status": status, "untrue": sorted(untrue), "untrue_not_named": max(0, most - len(untrue)),
            "codes": sorted(codes), "moved": counts.get("moved"), "not_measured": counts.get("not_measured")}


def _report(project: str, state: Path, days: int, today: date) -> dict[str, Any]:
    lines, damage = _read(state, project)
    row, last_full = 0, today - timedelta(days=1)
    while _verdict(last_full - timedelta(days=row), lines, damage)["status"] == "clean":
        row += 1
    now = _verdict(today, lines, damage)
    return {"project_id": project, "clean_in_a_row": row, "last_full_day": last_full.isoformat(),
            "today": None if now["status"] == "no run" else now,
            "days": [_verdict(last_full - timedelta(days=back), lines, damage) for back in range(days)],
            "unreadable": sorted({code for _, _, code in damage})}


def _text(one: dict[str, Any]) -> str:
    more = f" and {one['untrue_not_named']} more" if one["untrue_not_named"] else ""
    out = f"{one['day']} {one['status']}" + (f": {', '.join(one['untrue'])}{more}" if one["untrue"] else "")
    out += f" ({', '.join(one['codes'])})" if one["codes"] else ""
    if one["status"] == "clean" and (one["moved"] or one["not_measured"]):
        out += f" ({one['moved']} moved, {one['not_measured']} without a source to compare)"
    return out


def run(args: Any) -> int:
    if not hasattr(args, "days"):  # the context of ``daily`` carries no options
        return _daily(args)
    project = (args.project_id or os.environ.get("VNX_PROJECT_ID") or "").strip()
    if not _PROJECT.fullmatch(project) or not 1 <= args.days <= DAYS_MAX:
        print(f"error: --project-id or VNX_PROJECT_ID must name a project, and --days be 1 to {DAYS_MAX}", file=sys.stderr)
        return 2
    state = Path(args.state_dir or resolve_central_data_dir(project) / "state")
    report = _report(project, state, args.days, getattr(args, "today", None) or datetime.now(timezone.utc).date())
    today = [f"{_text(report['today'])} [today, not in the row yet]"] if report["today"] else []
    print(json.dumps(report, allow_nan=False) if args.json else "\n".join([
        *today, *map(_text, report["days"]), f"clean days in a row, up to {report['last_full_day']}: {report['clean_in_a_row']}"]))
    for code in report["unreadable"]:
        print(f"error: {code} in {LEDGER_NAME}", file=sys.stderr)
    return 1 if report["unreadable"] else 0
