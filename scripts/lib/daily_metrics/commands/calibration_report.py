"""``calibration-report``: write the weekly calibration report per reviewer seat.

Two reports per run under ``<state_dir>/review_calibration/``, each as
``<YYYY>-W<ww>.md`` and ``.json``: the last full ISO week before ``now``
(``final``) and the week of ``now`` (``running``, rewritten on every run). A week
whose ``.json`` says ``final`` is never rewritten, in either role, and is printed
as ``null``; a ``.json`` whose status cannot be told writes neither week and
exits 1. The table is the one
``scripts/review_calibration_report.py`` prints. A ledger that cannot be counted
is never shown as a week with zero rounds: an absent one (a project without
review rounds) writes nothing and exits 0, an unreadable one writes nothing and
exits 1. A malformed line is named in the report as not counted. Re-asks that booked
``unavailable`` are counted too, also without a round ledger; when their file
cannot be read at all, nothing is written and it exits 1.
"""

from __future__ import annotations

import fcntl
import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import review_rounds
from atomic_io import atomic_write_json, atomic_write_text
from daily_metrics.collect import load_module
from daily_metrics.commands.propose import _resolve
from project_root import resolve_central_data_dir

# Loaded by file path: putting ``scripts/`` on ``sys.path`` would let
# ``scripts/daily_metrics.py`` shadow the ``daily_metrics`` package.
_report_script = load_module(
    "daily_metrics._review_calibration_report",
    Path(__file__).resolve().parents[3] / "review_calibration_report.py",
)

#: ``daily`` runs this after ``verdict`` (20).
DAILY_STEP = 30

EXIT_OK = 0
EXIT_UNREADABLE = 1
EXIT_REFUSED = 2


def register(subparsers: Any) -> None:
    """Add the ``calibration-report`` subcommand with the shared options."""
    parser = subparsers.add_parser(
        "calibration-report", help="write the weekly calibration report per reviewer seat")
    for option in ("--project-id", "--now", "--store", "--state-dir"):
        parser.add_argument(option, dest=option[2:].replace("-", "_"), default=None)


def _week_report(ledger: Path, project_id: str, moment: datetime, status: str,
                 now: datetime) -> dict[str, Any]:
    report = _report_script.build_report(ledger, project_id=project_id, weeks=1, now=moment)
    lost = [bad for bad in report["unreadable_lines"] if bad["line"] is None]
    if lost:  # a week written without the whole file would be kept as final
        raise ValueError(f"{lost[0]['file']} could not be read ({lost[0]['error']})")
    return {**report, "iso_week": report["weeks"][0], "status": status,
            "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ")}


def _is_final(path: Path) -> bool:
    """Whether the week at ``path`` is already final; raises when that cannot be told."""
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if path.is_symlink():
            raise ValueError(f"{path} is a dangling symlink; not overwriting it") from None
        return False
    except ValueError as exc:
        raise ValueError(f"{path} cannot be parsed ({exc}); not overwriting it") from exc
    status = document.get("status") if isinstance(document, dict) else None
    if status not in ("final", "running"):
        raise ValueError(f"{path} has no known status ({status!r}); not overwriting it")
    return status == "final"


def _write(directory: Path, report: dict[str, Any]) -> Path:
    """Write ``.md`` then ``.json``: the ``.json`` status marks the pair as complete."""
    header = [
        f"# Review calibration {report['iso_week']}", "",
        f"- project: {report['project_id']}",
        f"- ISO week: {report['iso_week']}",
        f"- status: {report['status']}",
        f"- generated_at: {report['generated_at']}",
        f"- ledger: {report['ledger']}",
    ]
    markdown = directory / f"{report['iso_week']}.md"
    table = _report_script.render_table(report)
    atomic_write_text(markdown, "\n".join([*header, "", "```text", table, "```", ""]))
    atomic_write_json(directory / f"{report['iso_week']}.json", report)
    return markdown


def _write_weeks(directory: Path, final: dict[str, Any], running: dict[str, Any]) -> dict[str, Any]:
    """Check both weeks, then write, under one lock; a final week is kept (``None``)."""
    directory.mkdir(parents=True, exist_ok=True)
    with open(directory / ".lock", "a", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        reports = {"final": final, "running": running}
        kept = {role: _is_final(directory / f"{report['iso_week']}.json")
                for role, report in reports.items()}
        return {role: None if kept[role] else str(_write(directory, report))
                for role, report in reports.items()}


def run(args: Any) -> int:
    """Write both weeks and print one JSON line; see the module doc."""
    project_id, now, _store = _resolve(args)
    if project_id is None:
        print("error: --project-id or VNX_PROJECT_ID is required", file=sys.stderr)
        return EXIT_REFUSED
    given = getattr(args, "state_dir", None)
    state_dir = Path(given) if given else resolve_central_data_dir(project_id) / "state"
    ledger = review_rounds.ledger_path(state_dir / "review_gates")
    try:
        unavailable = ledger.with_name(_report_script.gate_calibration.UNAVAILABLE_LEDGER)
        if review_rounds.ledger_state(ledger) == "absent" and not os.path.lexists(unavailable):
            print(json.dumps({"calibration_report": "ledger_absent", "ledger": str(ledger)}))
            return EXIT_OK
        final = _week_report(ledger, project_id, now - timedelta(weeks=1), "final", now)
        running = _week_report(ledger, project_id, now, "running", now)
    except (review_rounds.RoundLedgerError, OSError, ValueError) as exc:
        print(json.dumps({"calibration_report": "ledger_unreadable", "reason": str(exc)}))
        return EXIT_UNREADABLE
    try:
        written = _write_weeks(state_dir / "review_calibration", final, running)
    except (OSError, ValueError) as exc:
        print(f"error: calibration report not written: {exc}", file=sys.stderr)
        return EXIT_UNREADABLE
    print(json.dumps({"calibration_report": written}))
    return EXIT_OK
