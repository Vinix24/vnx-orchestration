#!/usr/bin/env python3
"""First-round PASS and the share of PRs with a FAIL on the codex seat, per window.

Read-only over the round ledger (``review_gates/rounds.ndjson``). ``--baseline``
runs the window of the 15-11 measurement and refuses to report when the numbers
no longer reproduce it.

Exit codes: 0 reported, 2 no usable ledger or usage, 3 definition drift.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))

import review_rounds  # noqa: E402
from atomic_io import atomic_write_text  # noqa: E402
# Private on purpose: the D1 rule is used, not copied, so the two cannot drift.
from review_finding_source import _calibration_exclusion  # noqa: E402

BASELINE_SINCE = "2026-11-01T00:00:00Z"
BASELINE_UNTIL = "2026-11-15T11:20:00Z"
BASELINE_PRS, BASELINE_FIRST_PASS, BASELINE_FAIL_PRS, BASELINE_FAIL_ROUNDS = 596, 501, 102, 146
BASELINE_FIRST_PASS_PERCENT, BASELINE_FAIL_PERCENT = 84, 17
MIN_PRS = 30
_Z95 = 1.959964


class Unusable(Exception):
    """The ledger cannot carry a measurement."""


def _moment(text: str) -> datetime:
    """An aware UTC time; ``ValueError`` for anything else."""
    moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        raise ValueError(f"{text!r} names no time zone")
    return moment.astimezone(timezone.utc)


def _bound(text: str, clock: str) -> str:
    """A ``--since``/``--until`` value as a UTC timestamp; a bare date takes ``clock``."""
    stamp = f"{text}T{clock}Z" if len(text) == 10 else text
    return _moment(stamp).strftime("%Y-%m-%dT%H:%M:%SZ")


def _codex_rows(path: Path, since: str, until: Optional[str]) -> List[review_rounds.RoundLine]:
    """The codex-seat lines recorded in the window (both ends included), oldest first."""
    ledger = review_rounds.read_ledger(path)
    if not ledger.exists:
        raise Unusable(f"no round ledger at {path}")
    if ledger.bad:
        first = ledger.bad[0]
        raise Unusable(f"{len(ledger.bad)} unreadable ledger line(s), first line {first.number}: {first.error}")
    start, end = _moment(since), _moment(until) if until else None
    dated = []
    for line in ledger.lines:
        if line.seat != review_rounds.CODEX_SEAT:
            continue
        try:
            at = _moment(line.recorded_at)
        except ValueError as exc:
            raise Unusable(f"ledger line of PR #{line.pr_number} has no usable recorded_at: {exc}") from exc
        if at >= start and (end is None or at <= end):
            dated.append((at, line))
    projects = sorted({line.project_id for _, line in dated})
    if len(projects) > 1:
        raise Unusable(f"the ledger window mixes projects {projects}; one measurement covers one project")
    return [line for _, line in sorted(dated, key=lambda item: item[0])]


def _share(count: int, n: int) -> Dict[str, Any]:
    """The count, its percentage and the Wilson 95% interval, all in percent."""
    p, z2 = count / n, _Z95 * _Z95
    centre = p + z2 / (2 * n)
    spread = _Z95 * math.sqrt(p * (1 - p) / n + z2 / (4 * n * n))
    interval = [round(100 * (centre + sign * spread) / (1 + z2 / n), 1) for sign in (-1, 1)]
    return {"count": count, "percent": round(100 * p, 1), "wilson95": interval}


def measure(path: Path, since: str, until: Optional[str]) -> Dict[str, Any]:
    """The window's numbers; below ``MIN_PRS`` PRs only ``n``."""
    per_pr: Dict[Tuple[str, int], List[review_rounds.RoundLine]] = {}
    for line in _codex_rows(path, since, until):
        per_pr.setdefault((line.project_id, line.pr_number), []).append(line)
    result: Dict[str, Any] = {"since": since, "until": until, "n": len(per_pr)}
    if len(per_pr) < MIN_PRS:
        return result
    first_pass = fail_prs = fail_rounds = set_aside = 0
    for lines in per_pr.values():
        rounds = review_rounds.codex_rounds(lines)
        # No round at all would be a PR of re-anchored verdicts only: never a PASS.
        first_pass += bool(rounds) and rounds[0].verdict == "pass"
        fails = [r for r in rounds if r.verdict == review_rounds.VERDICT_FAIL]
        real = sum(1 for r in fails if not _calibration_exclusion(r.calibration))
        fail_prs += real > 0
        fail_rounds += real
        set_aside += len(fails) - real
    result.update(
        first_round_pass=_share(first_pass, len(per_pr)), prs_with_fail=_share(fail_prs, len(per_pr)),
        fail_rounds=fail_rounds, calibration_fail_rounds=set_aside,
    )
    return result


def drifted(result: Dict[str, Any]) -> bool:
    """True unless the PR count is within 1% and both shares within 1 point of the baseline."""
    # A window too small to carry shares has a PR count far off the baseline, so it stops here.
    if abs(result["n"] - BASELINE_PRS) > BASELINE_PRS * 0.01:
        return True
    return (abs(result["first_round_pass"]["percent"] - BASELINE_FIRST_PASS_PERCENT) > 1
            or abs(result["prs_with_fail"]["percent"] - BASELINE_FAIL_PERCENT) > 1)


def markdown(result: Dict[str, Any]) -> str:
    def cell(name: str) -> str:
        if name not in result:
            return f"not shown (n < {MIN_PRS})"
        share = result[name]
        low, high = share["wilson95"]
        return f"{share['count']} ({share['percent']}%, 95% {low}-{high}%)"

    rows = [
        ("PRs", BASELINE_PRS, result["n"]),
        ("First-round PASS", f"{BASELINE_FIRST_PASS} ({BASELINE_FIRST_PASS_PERCENT}%)", cell("first_round_pass")),
        ("PRs with a FAIL", f"{BASELINE_FAIL_PRS} ({BASELINE_FAIL_PERCENT}%)", cell("prs_with_fail")),
        ("FAIL rounds", BASELINE_FAIL_ROUNDS, result.get("fail_rounds", "not shown")),
        ("Calibration FAIL rounds", "-", result.get("calibration_fail_rounds", "not shown")),
    ]
    head = f"Window: {result['since']} to {result['until'] or 'end of ledger'}, codex seat.\n\n"
    table = "| Measure | Baseline 15-11 | Window |\n|---|---|---|\n"
    return head + table + "".join(f"| {a} | {b} | {c} |\n" for a, b, c in rows)


def _parse(argv: Optional[List[str]]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    window = parser.add_mutually_exclusive_group(required=True)
    window.add_argument("--baseline", action="store_true", help="the pinned 15-11 window")
    window.add_argument("--since", help="start date or UTC timestamp")
    parser.add_argument("--until", help="end date or UTC timestamp, included")
    parser.add_argument("--ledger", type=Path, help="ledger file; default: the project's state dir")
    parser.add_argument("--report", type=Path, help="also write a Markdown table here")
    args = parser.parse_args(argv)
    if args.baseline and args.until:
        parser.error("--baseline has a fixed window; --until does not apply")
    try:
        args.since = BASELINE_SINCE if args.baseline else _bound(args.since, "00:00:00")
        args.until = BASELINE_UNTIL if args.baseline else args.until and _bound(args.until, "23:59:59")
    except ValueError as exc:
        parser.error(f"not a date or UTC timestamp: {exc}")
    return args


def main(argv: Optional[List[str]] = None) -> int:
    args = _parse(argv)
    try:
        path = args.ledger or review_rounds.ledger_path(review_rounds.store_state_dir() / "review_gates")
        result = measure(path, args.since, args.until)
        if args.baseline and drifted(result):
            print("definition drift")
            return 3
        if args.report:
            atomic_write_text(args.report, markdown(result))
    except (Unusable, review_rounds.RoundLedgerError, OSError, RuntimeError) as exc:
        print(f"review_outcome_baseline: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
