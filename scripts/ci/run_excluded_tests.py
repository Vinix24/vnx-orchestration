#!/usr/bin/env python3
"""Run each excluded row without ``runs-in=`` in its own pytest; exit 2 only when the list is unreadable."""

from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import exclusion_list  # noqa: E402

def _passed(report: Path) -> int:  # 0 when the junit report cannot say
    try:
        suites = ET.parse(report).getroot().iter("testsuite")
        return sum(int(s.attrib["tests"]) - sum(int(s.attrib[k]) for k in ("skipped", "failures", "errors"))
                   for s in suites)
    except (OSError, ET.ParseError, KeyError, ValueError):
        return 0


def run_row(root: Path, target: str, limit: float) -> str:
    with tempfile.TemporaryDirectory() as scratch:
        report = Path(scratch) / "junit.xml"
        command = [sys.executable, "-m", "pytest", target, "-q", f"--junitxml={report}"]
        try:
            process = subprocess.Popen(command, cwd=root, start_new_session=True)
        except OSError as exc:
            print(f"cannot start pytest for {target}: {exc}", file=sys.stderr)
            return "not_started"
        try:
            code = process.wait(timeout=limit)
        except subprocess.TimeoutExpired:
            return "timed_out"
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):  # vnx-silent-except: the group is already gone
                pass
            process.wait()
        if code == 1:
            return "red"
        if code == 0 and _passed(report):
            return "green"  # a run that only skipped also exits 0 and is not green
        return "no_tests" if code == 5 else f"no_tests (exit {code})"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", nargs="?", default=".")
    parser.add_argument("--summary")
    parser.add_argument("--row-seconds", type=float, default=300)
    parser.add_argument("--total-seconds", type=float, default=1200)
    parser.add_argument("--today", type=date.fromisoformat, default=date.today())
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    try:
        rows = exclusion_list.parse_rows((root / "scripts/ci/test_exclusions.txt").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        print(f"cannot read the exclusion list: {exc}", file=sys.stderr)
        return 2
    deadline = time.monotonic() + args.total_seconds
    table = ["| row | outcome | seconds | open item | end |", "|---|---|---|---|---|"]
    green = []
    for row in rows:
        found, _ = exclusion_list.fields(row)
        if "runs-in" in found:
            continue
        oi, until = found.get("oi", "no open item"), found.get("until", "no end")
        try:
            end = f"{until} (ended)" if args.today > date.fromisoformat(until) else until
        except ValueError:
            end = f"{until} (not a date)"
        start, outcome = time.monotonic(), "not_measured"
        if start < deadline:
            print(f"== {row.target}", flush=True)
            outcome = run_row(root, row.target, min(args.row_seconds, deadline - start))
        table.append(f"| {row.target} | {outcome} | {time.monotonic() - start:.0f} | {oi} | {end} |")
        if outcome == "green":
            green.append(f"green: {row.target} ({oi}), take it off the list or write in the item why it stays")
    text = "\n".join(table + ([""] + green if green else [])) if len(table) > 2 else "no excluded tests"
    print(text, flush=True)
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as handle:
            handle.write(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
