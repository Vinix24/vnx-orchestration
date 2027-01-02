#!/usr/bin/env python3
"""vnx change list and show: the local changes of this project, read-only (ADR-124). Exit codes: docs/EXIT_CODES.md."""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))

import change_store as cs
from gate_obligations import LOCAL_BASE, change_label, pr_number_from_pr_id
from project_root import resolve_project_id
from vnx_ids import PROJECT_ID_RE

ACTIVE = ("open", "unresolved")


def _shown(text: str) -> str:  # a builder's text, for a terminal
    return "".join(c if c.isprintable() else "?" for c in text)


def _number(text: str) -> int:
    local = pr_number_from_pr_id(text) if re.fullmatch(r"(?i)L-[0-9]+", text) else None
    number = int(text) if re.fullmatch(r"9[0-9]{8}", text) else local
    if number is None or number <= LOCAL_BASE:
        raise argparse.ArgumentTypeError("not the number of a local change (L-12 or 900000012)")
    return number


def _read(state_dir: Path, project_id: str):
    """Rows, ledger lines and the differences, each difference with the state on both sides."""
    if not os.path.lexists(state_dir):
        return {}, [], []
    rows = {row["change_number"]: row for row in cs.list_changes(state_dir, project_id)}
    differences = cs.ledger_differences(state_dir, project_id)
    lines = cs.change_lines(state_dir, project_id)
    last = {line["change_number"]: line for line in lines}
    for found in differences:
        number = found["change_number"]
        found["row_state"] = rows.get(number, {}).get("state")
        found["line_state"] = last.get(number, {}).get("state")
    return rows, lines, differences


def _difference_text(found: dict) -> str:
    return (f"{change_label(found['change_number'])} differs from the ledger ({found['problem']}): "
            f"row {found['row_state'] or 'none'}, ledger {found['line_state'] or 'none'}")


def _list(args, state_dir: Path, project_id: str) -> int:
    rows, _, differences = _read(state_dir, project_id)
    wanted = (args.state,) if args.state else ACTIVE
    shown = [row for _, row in sorted(rows.items()) if row["state"] in wanted]
    others = 0 if args.state else len(rows) - len(shown)
    if args.json:
        print(json.dumps({"changes": shown, "others": others, "differences": differences}, indent=2))
        return 0
    for row in shown:
        print(f"{change_label(row['change_number'])}  {row['state']}  {_shown(row['branch'])}  "
              f"{_shown(row['head_sha'][:9])}  {_shown(row['title'])}")
    if others or not shown:
        none = f"No {args.state} changes." if args.state else "No local changes."
        print(f"{others} more in another state (merged or closed)" if others else none)
    for found in differences:
        print(_difference_text(found))
    return 0


def _step(name: str, old: str, new: str) -> str:
    if name in ("head_sha", "base_sha"):
        return f"{name.split('_')[0]} {old[:9]} -> {new[:9]}"
    return f"{name} {old} -> {new}"


def _history(lines: list) -> list:
    """(time, what changed) per ledger line of one change, oldest first."""
    history, before = [], None
    for line in lines:
        if before is None:
            what = [f"{line['state']}, head {line['head_sha'][:9]}"]
        else:
            what = [_step(name, before[name], line[name])
                    for name in ("state", "head_sha", "base_sha", "branch", "title") if before[name] != line[name]]
        history.append({"time": line["updated_at"], "what": ", ".join(what) or "no field changed"})
        before = line
    return history


def _unreadable_results(results_dir: Path, number: int) -> list:
    """Names of the result files of this change that are no JSON object; the seat reader skips them silently."""
    if not os.path.lexists(results_dir):
        return []
    os.listdir(results_dir)  # a folder that cannot be listed must raise, a glob would answer "no file"
    import closure_verifier
    bad = []
    for path in closure_verifier._pr_scoped_json_candidates(results_dir, str(number)):
        try:
            if not isinstance(json.loads(path.read_text(encoding="utf-8")), dict):
                bad.append(path.name)
        except (OSError, ValueError):
            bad.append(path.name)
    return bad


def _verdicts(state_dir: Path, row: dict) -> dict:
    """The verdict per review seat for this head, by the seat evaluation of the merge door (no round count)."""
    import review_seat_evaluation as seats
    from vnx_paths import ensure_env
    ensure_env()
    number, results_dir = row["change_number"], state_dir / "review_gates" / "results"
    bad = _unreadable_results(results_dir, number)
    found = seats.evaluate_review_seats(str(number), results_dir, branch=row["branch"], head_sha=row["head_sha"],
                                        round_ledger=False, by_risk=False)
    rejected = {rejection.seat or rejection.gate: rejection.gate for rejection in found.blocking}
    names = [fill.seat for fill in found.fills]
    anywhere = seats.SeatScope(str(number), results_dir, row["branch"], None, None)
    older = seats.records_on_head(anywhere, {}, seats.reviewer_gates(names))
    elsewhere = {entry.seat for entries in older.values() for entry in entries
                 if entry.record.get("commit_sha") != row["head_sha"]}
    verdicts = []
    for fill in found.fills:
        verdict = ("fail" if fill.seat in rejected else "unreadable" if bad else "pass" if fill.filled else
                   "not filled" if fill.record is not None else "other head" if fill.seat in elsewhere else "none")
        verdicts.append({"seat": fill.seat, "verdict": verdict})
    verdicts += [{"seat": seat, "verdict": "fail"} for seat in rejected if seat not in names]
    return {"verdicts": verdicts, "seats_error": found.required.error, "unreadable_results": bad}


def _show(args, state_dir: Path, project_id: str) -> int:
    rows, lines, differences = _read(state_dir, project_id)
    number, row = args.number, rows.get(args.number)
    mine = [line for line in lines if line["change_number"] == number]
    if row is None and not mine:
        print(f"vnx change: unknown_change: this project has no {change_label(number)}", file=sys.stderr)
        return 1
    data = {"change": row, "lines": _history(mine),
            "differences": [found for found in differences if found["change_number"] == number]}
    if row is not None:
        try:
            data.update(_verdicts(state_dir, row))
        except Exception as exc:  # the type only: the text can repeat a title or a branch
            raise cs.ChangeError("verdicts_unreadable", type(exc).__name__) from exc
    if args.json:
        print(json.dumps(data, indent=2))
        return 0
    print(change_label(number))
    for name, value in (row or {}).items():
        print(f"  {name}: {_shown(str(value))}")
    print("ledger:")
    for entry in data["lines"]:
        print(f"  {_shown(entry['time'])}  {_shown(entry['what'])}")
    if row is not None:
        print("verdicts for this head:")
        for entry in data["verdicts"]:
            print(f"  {entry['seat']}: {entry['verdict']}")
        if data["seats_error"]:
            print(f"  seats unknown: {_shown(data['seats_error'])}")
        for name in data["unreadable_results"]:
            print(f"  unreadable result file: {_shown(name)}")
    for found in data["differences"]:
        print(_difference_text(found))
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="vnx change", allow_abbrev=False)
    subs = parser.add_subparsers(dest="command", required=True)
    listing = subs.add_parser("list", allow_abbrev=False, help="open and unresolved changes")
    listing.add_argument("--state", choices=cs.STATES)
    listing.set_defaults(run=_list)
    show = subs.add_parser("show", allow_abbrev=False, help="one change: row, ledger lines and verdicts")
    show.add_argument("number", type=_number, help="L-12 or 900000012")
    show.set_defaults(run=_show)
    for sub in (listing, show):
        sub.add_argument("--json", action="store_true")
    return parser


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    logging.getLogger().addHandler(logging.NullHandler())  # a log line can hold content; the error line says what failed
    try:
        project_id = resolve_project_id()
    except RuntimeError:
        project_id = ""  # vnx-silent-except: refused on the next line
    if not PROJECT_ID_RE.fullmatch(project_id):
        print("vnx change: invalid_project: no valid project id here; run it in a project", file=sys.stderr)
        return 2
    try:
        from vnx_paths import resolve_paths
        return args.run(args, Path(resolve_paths()["VNX_STATE_DIR"]), project_id)
    except cs.ChangeError as exc:
        print(f"vnx change: {_shown(str(exc))}", file=sys.stderr)
    except Exception as exc:
        print(f"vnx change: unexpected: {type(exc).__name__}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
