"""``lead-time``, read-only. Exit 0 with the hours, 1 with why there are none, 2 for a refused call."""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

import operator_queue
from daily_metrics import lead_time
from daily_metrics.sources.ci_attempts import RECEIPTS_NAME
from project_root import resolve_central_data_dir

_PROJECT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")


def register(subparsers: Any) -> None:
    parser = subparsers.add_parser("lead-time", help="where the hours of a project went")
    for option in ("--project-id", "--since", "--until", "--state-dir"):
        parser.add_argument(option, default=None)
    parser.add_argument("--json", action="store_true")


def _moment(option: str, value: str | None):
    parsed = None if value is None else lead_time.parse_time(value)
    if value is not None and parsed is None:
        raise ValueError(f"{option} must be an ISO datetime, got {value!r}")
    return parsed


def _inbox(project_id: str, state: Path, window: dict[str, str]) -> dict[str, Any]:
    if not (state / operator_queue.LEDGER_FILENAME).exists():
        return {"reason": "no inbox ledger"}
    try:
        lines = operator_queue.read_lines(project_id, state_dir=state)
    except operator_queue.QueueUnreadable as exc:
        return {"reason": f"the inbox ledger cannot be read: {exc}"}
    return lead_time.questions(lines, *(lead_time.parse_time(window[end]) for end in ("from", "to")))


def _report(project_id: str, state: Path, args: Any) -> dict[str, Any]:
    since, until = _moment("--since", args.since), _moment("--until", args.until)
    if since and until and until <= since:  # an empty window has no hours to split
        raise ValueError("--until must be after --since")
    try:
        ledger = lead_time.read_ledger(state / RECEIPTS_NAME, project_id)
    except OSError as exc:
        return {"reason": f"the receipts ledger cannot be read ({type(exc).__name__})", "not_measured": []}
    report = lead_time.measure(ledger, since=since, until=until)
    if not report["reason"]:
        report["inbox"] = _inbox(project_id, state, report["window"])
    return report


def _hours(seconds: float | None) -> str:
    return "unknown" if seconds is None else f"{seconds / 3600:.1f} h"


def _render(report: dict[str, Any]) -> list[str]:
    out = [f"lead time of {report['project_id']}"]
    if report["reason"]:
        out.append(report["reason"])
    else:
        window, length = report["window"], _hours(report["window_seconds"])
        out.append(f"window: {window['from']} to {window['to']} ({length})")
        out += [f"  {name}: {_hours(value)}" for name, value in report["seconds"].items()]
        out.append(f"silent gaps: {report['silent_gaps']['count']}")
        out += [f"  {g['from']} to {g['to']} ({_hours(g['seconds'])})"
                for g in report["silent_gaps"]["longest"]]
        inbox = report["inbox"]
        if "reason" in inbox:
            out.append(f"inbox questions: not measured, {inbox['reason']}")
        else:
            out.append(f"inbox questions: {inbox['asked']} asked, {inbox['answered']} answered, "
                       f"{inbox['still_open']} still open; to the answer: median "
                       f"{_hours(inbox['median_seconds_to_answer'])}, "
                       f"max {_hours(inbox['max_seconds_to_answer'])}")
            out.append(f"  this {inbox['note']}")
    for entry in report["not_measured"]:
        count = entry["count"]
        number = f"{count:.1f}" if isinstance(count, float) else str(count)
        items = f" ({'; '.join(entry['items'])})" if "items" in entry else ""
        out.append(f"not_measured {entry['reason']}: {number}{items}")
    return out


def run(args: Any) -> int:
    project_id = (args.project_id or os.environ.get("VNX_PROJECT_ID") or "").strip()
    if not _PROJECT.fullmatch(project_id):
        print("error: --project-id or VNX_PROJECT_ID must name a project", file=sys.stderr)
        return 2
    state = Path(args.state_dir or resolve_central_data_dir(project_id) / "state")
    report = {"project_id": project_id, **_report(project_id, state, args)}
    print(json.dumps(report, allow_nan=False) if args.json else "\n".join(_render(report)))
    return 1 if report["reason"] else 0
