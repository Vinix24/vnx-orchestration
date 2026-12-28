#!/usr/bin/env python3
"""Weekly calibration report per reviewer seat, read from ``review_gates/rounds.ndjson``
and, for re-asks that booked ``unavailable``, ``review_gates/calibration_unavailable.ndjson``.

Read-only: it opens both append-only ledgers for reading and writes nothing.
A missing, unreadable or partly malformed ledger is reported as such and is never
shown as a week with zero contradictions (exit 2 when the ledger cannot be read).
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))

import gate_calibration  # noqa: E402
import review_rounds  # noqa: E402

EXIT_UNREADABLE = 2
RAISED, CONFIRMED, NOT_RUN, REFUSED_PREFIX = "raised_to_blocking", "confirmed_advisory", "not_run", "refused:"
COLUMNS = ("rounds", "contradictions", "raised_to_blocking", "confirmed_advisory", "refused_or_not_run", "other")


def _week_of(recorded_at: Any) -> Optional[str]:
    if not isinstance(recorded_at, str):
        return None
    try:
        when = datetime.fromisoformat(recorded_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        return None
    year, week, _day = when.astimezone(timezone.utc).isocalendar()
    return f"{year}-W{week:02d}"


def _window(now: datetime, weeks: int) -> List[str]:
    now = now.astimezone(timezone.utc)
    return [
        "{}-W{:02d}".format(*(now - timedelta(weeks=back)).isocalendar()[:2])
        for back in range(weeks - 1, -1, -1)
    ]


def _bucket(calibration: Any) -> Tuple[str, str]:
    """(column, reason) for one calibration value; anything unrecognised is ``other``, never a pass."""
    result = calibration.get("reask_result") if isinstance(calibration, dict) else None
    if result == RAISED:
        return "raised_to_blocking", result
    if result == CONFIRMED:
        return "confirmed_advisory", result
    if isinstance(result, str) and (result == NOT_RUN or result.startswith(REFUSED_PREFIX)):
        return "refused_or_not_run", result
    return "other", repr(result)


def _raw_rows(text: str, bad_numbers: set) -> List[Tuple[int, Dict[str, Any]]]:
    rows = []
    for number, raw in enumerate(text.splitlines(), start=1):
        if number in bad_numbers or not raw.strip():
            continue
        data = json.loads(raw)
        if isinstance(data, dict) and data.get("kind") is None:
            rows.append((number, data))
    return rows


def _unavailable_problem(row: Any) -> str:
    """Why a line of the unavailable ledger cannot be counted; ``""`` when it can."""
    if not isinstance(row, dict) or row.get("schema") != gate_calibration.UNAVAILABLE_SCHEMA:
        return "not a line of a known schema"
    for name in ("project_id", "seat", "execution_id"):
        if not isinstance(row.get(name), str):
            return f"{name} is not a string"
    if not isinstance(row.get("calibration"), dict):
        return "calibration is not an object"
    return "" if _week_of(row.get("recorded_at")) else "recorded_at is no timestamp with a zone"


def _unavailable_rows(path: Path) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """``(rows, unreadable)``, one row per execution; an absent file has neither."""
    try:
        if review_rounds.ledger_state(path) == "absent":
            return [], []
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:  # named in the report, never read as no lines
        return [], [{"file": path.name, "line": None, "error": str(exc)}]
    rows: Dict[Any, Dict[str, Any]] = {}
    bad: List[Dict[str, Any]] = []
    for number, raw in enumerate(lines, start=1):
        if not raw.strip():
            continue
        try:
            row = json.loads(raw)
            problem = _unavailable_problem(row)
        except ValueError as exc:
            problem = str(exc)
        if problem:
            bad.append({"file": path.name, "line": number, "error": problem})
            continue
        execution = row["execution_id"] or number  # a line without an id is its own execution
        rows.setdefault((row["project_id"], row["seat"], execution), row)
    return list(rows.values()), bad


def _cell(cells: Dict[Tuple[str, str], Dict[str, Any]], seat: str, week: str) -> Dict[str, Any]:
    return cells.setdefault((seat, week), {**{c: 0 for c in COLUMNS}, "reasons": Counter()})


def _count_contradiction(cell: Dict[str, Any], calibration: Any) -> None:
    cell["contradictions"] += 1
    column, reason = _bucket(calibration)
    cell[column] += 1
    if column in ("refused_or_not_run", "other"):
        cell["reasons"][reason] += 1


def build_report(ledger_file: Path, *, project_id: str = "", weeks: int = 4, seat: str = "",
                 now: Optional[datetime] = None) -> Dict[str, Any]:
    """The report dict. Raises :class:`review_rounds.RoundLedgerError` when the round ledger cannot be read.

    A round ledger that does not exist is one without rounds only when there are unavailable re-asks to show.
    """
    ledger_file = Path(ledger_file)
    unavailable, unavailable_bad = _unavailable_rows(ledger_file.with_name(gate_calibration.UNAVAILABLE_LEDGER))
    absent = review_rounds.ledger_state(ledger_file) == "absent"
    if absent and not (unavailable or unavailable_bad):
        raise review_rounds.RoundLedgerError(f"round ledger {ledger_file} does not exist")
    try:
        text = "" if absent else ledger_file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise review_rounds.RoundLedgerError(f"round ledger {ledger_file} could not be read ({exc})") from exc
    parsed = review_rounds.parse_ledger(ledger_file, text)
    window = _window(now or datetime.now(timezone.utc), weeks)
    cells: Dict[Tuple[str, str], Dict[str, Any]] = {}
    undated: List[int] = []
    for number, row in _raw_rows(text, {bad.number for bad in parsed.bad}):
        if project_id and row.get("project_id") != project_id:
            continue
        if seat and row.get("seat") != seat:
            continue
        week = _week_of(row.get("recorded_at"))
        if week is None:
            undated.append(number)
            continue
        if week not in window:
            continue
        cell = _cell(cells, str(row.get("seat")), week)
        cell["rounds"] += 1
        if "calibration" in row:
            _count_contradiction(cell, row["calibration"])
    for row in unavailable:
        if (project_id and row["project_id"] != project_id) or (seat and row["seat"] != seat):
            continue
        week = _week_of(row["recorded_at"])
        if week in window:
            _count_contradiction(_cell(cells, row["seat"], week), row["calibration"])
    report = {
        "ledger": str(ledger_file), "project_id": project_id, "weeks": window,
        "rows": [
            {"seat": key[0], "week": key[1], **{c: cell[c] for c in COLUMNS}, "reasons": dict(cell["reasons"])}
            for key, cell in sorted(cells.items(), key=lambda item: (item[0][0], item[0][1]))
        ],
        "unreadable_lines": [{"line": bad.number, "error": bad.error} for bad in parsed.bad],
        "undated_lines": undated,
    }
    report["unreadable_lines"] += unavailable_bad
    return report


def _where(bad: Dict[str, Any]) -> str:
    """A round-ledger line by number; another file by its name, and its line when one is known."""
    if "file" not in bad:
        return str(bad["line"])
    return bad["file"] if bad["line"] is None else f"{bad['file']}:{bad['line']}"


def render_table(report: Dict[str, Any]) -> str:
    head = ["seat", "week", "rounds", "contra", "raised", "pass", "refused/not_run", "other"]
    body = [
        [r["seat"], r["week"], r["rounds"], r["contradictions"], r["raised_to_blocking"],
         r["confirmed_advisory"], r["refused_or_not_run"], r["other"]] for r in report["rows"]
    ]
    table = [head] + [[str(v) for v in row] for row in body]
    widths = [max(len(row[i]) for row in table) for i in range(len(head))]
    out = [f"round ledger: {report['ledger']}  weeks: {report['weeks'][0]}..{report['weeks'][-1]}"]
    out += ["  ".join(v.ljust(w) for v, w in zip(row, widths)).rstrip() for row in table]
    if not body:
        out.append("(no rounds in the window; the ledger itself was readable)")
    for r in report["rows"]:
        if r["reasons"]:
            out.append(f"reasons {r['seat']} {r['week']}: " + ", ".join(f"{k}={v}" for k, v in sorted(r["reasons"].items())))
    if report["unreadable_lines"]:
        out.append("UNREADABLE lines (not counted): " + ", ".join(
            f"{_where(b)} ({b['error']})" for b in report["unreadable_lines"]))
    if report["undated_lines"]:
        out.append("UNDATED lines (not counted): " + ", ".join(str(n) for n in report["undated_lines"]))
    return "\n".join(out)


def _ledger_file(args: argparse.Namespace) -> Tuple[Path, str]:
    if args.state_dir:
        gates = Path(args.state_dir).expanduser() / "review_gates"
        return review_rounds.ledger_path(gates), args.project_id or review_rounds.store_project_id(gates)
    import vnx_paths

    gates = review_rounds.store_state_dir() / "review_gates"
    return review_rounds.ledger_path(gates), args.project_id or vnx_paths.resolve_project_id() or ""


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Weekly calibration report per reviewer seat (read-only).")
    parser.add_argument("--weeks", type=int, default=4)
    parser.add_argument("--seat", default="", help="only this gate/seat")
    parser.add_argument("--project-id", default="")
    parser.add_argument("--state-dir", default="")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.weeks < 1:
        parser.error("--weeks must be at least 1")
    try:
        path, project_id = _ledger_file(args)
        report = build_report(path, project_id=project_id, weeks=args.weeks, seat=args.seat)
    except (review_rounds.RoundLedgerError, OSError, ValueError) as exc:
        print(f"review_calibration_report: ledger unreadable: {exc}", file=sys.stderr)
        return EXIT_UNREADABLE
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else render_table(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
