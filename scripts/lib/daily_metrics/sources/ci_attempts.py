"""ADR-097 section 4: attempt metrics from ``state/ci_runs.ndjson``.

No ``collect(ctx)``: ``sources/ci.py`` calls :func:`attempt_metrics` and
publishes the result next to the merged-PR ``ci_duration_seconds_median``,
which it leaves alone (these are attempt metrics, a different population).

Population (ADR-097 section 1): the attempts of the project whose UTC ``day``
is the collected day; ``validate_record`` already guarantees ``event ==
pull_request`` and ``status == completed``. Unknown stays unknown: a missing
file, an unreadable file or a day the ``ci_runs`` beacon marks incomplete gives
every metric ``None`` with its reason, never 0. A field that is unknown on an
attempt a metric needs makes the whole value ``None`` (a partial value is not
the population's value); the partial figures stay in ``details``.

Rules stated once:

* Critical path: the job named most often; a tie goes to the name that sorts
  first. The share is over all completed PR attempts of the day.
* Red share: ``failure`` and ``timed_out`` are red, ``success`` is green, other
  recognised conclusions are counted in ``details.other_conclusions`` and sit
  in the denominator. One attempt with an unknown conclusion makes the value
  ``None``, because it could be red or green; ``details.bounds`` shows both ends.
* Repair round: a dispatch ``<dlv>-rN`` of a merged PR of the day, fired after
  the latest head of that PR whose attempts had completed, when that head has a
  red attempt and every review seat has a verdict on it, none FAIL. A FAIL is a
  review round, not counted. A round of a merged PR that cannot be tied to a
  head, or whose seat evidence is incomplete, is unknown. A round whose PR
  cannot be resolved from any dispatch record is listed in
  ``details.rounds_without_pr``: it cannot be placed in the population.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from daily_metrics import baseline
from daily_metrics.github_fetch import parse_timestamp
from daily_metrics.metric import ScalarMetric
from daily_metrics.sources import ci_runs
from project_root import resolve_central_data_dir
from review_rounds import (
    RoundLedgerError, ledger_path, ledger_seat_gates, read_ledger, unreadable_text,
)

SOURCE = "daily_metrics.sources.ci_attempts"
WALL_P50 = "ci_attempt_wall_seconds_p50"
WALL_P90 = "ci_attempt_wall_seconds_p90"
CRITICAL_SHARE = "ci_critical_path_job_share"
RED_SHARE = "ci_red_share"
RETRY_SHARE = "ci_retry_pass_share"
REPAIR_ROUNDS = "ci_red_repair_rounds_per_merged_pr"
IDS = (WALL_P50, WALL_P90, CRITICAL_SHARE, RED_SHARE, RETRY_SHARE, REPAIR_ROUNDS)
ATTEMPT_IDS = IDS[:-1]
SAMPLES_CAP = baseline.MAX_SAMPLES_PER_DAY
RED = frozenset({"failure", "timed_out"})
ROUND_ID = re.compile(r"(.+)-r(\d+)")
DB_NAME, RECEIPTS_NAME = "runtime_coordination.db", "t0_receipts.ndjson"
CI_RUNS_MISSING, CI_RUNS_UNREADABLE = "ci_runs_missing", "ci_runs_unreadable"
CI_RUNS_INCOMPLETE = "ci_runs_incomplete"
NO_ATTEMPTS = "no_ci_attempts_on_day"
DISPATCH_MISSING, DISPATCH_UNREADABLE = "dispatch_records_missing", "dispatch_records_unreadable"


def _unknown(metric_id: str, reason: str, **details: Any) -> ScalarMetric:
    return ScalarMetric(None, source=SOURCE, unknown_reason=reason, details=details)


def _all_unknown(reason: str, **details: Any) -> dict[str, ScalarMetric]:
    return {metric_id: _unknown(metric_id, reason, **details) for metric_id in ATTEMPT_IDS}


def _central(project_id: str) -> Path:
    return resolve_central_data_dir(project_id)


def _beacon_gap(project_id: str, day: date) -> tuple[str | None, dict[str, Any]]:
    """``(reason, details)`` when the ci_runs beacon names ``day`` incomplete or cannot be read."""
    path = _central(project_id) / "health" / "ci_runs.json"
    if not path.exists():
        return None, {"ci_runs_beacon": "missing"}
    try:
        beacon = json.loads(path.read_text(encoding="utf-8"))
        details = beacon["details"]
        if not isinstance(details, dict):
            raise TypeError("beacon details is not an object")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return CI_RUNS_UNREADABLE, {"ci_runs_beacon": f"unreadable: {type(exc).__name__}"}
    window = details.get("range")
    covered = (isinstance(window, list) and len(window) == 2
               and all(isinstance(item, str) for item in window)
               and window[0] <= day.isoformat() <= window[1])
    if details.get("coverage") == "incomplete" and covered:
        return CI_RUNS_INCOMPLETE, {"ci_runs_beacon": "incomplete",
                                    "ci_runs_writer_reason": details.get("reason")}
    return None, {"ci_runs_beacon": details.get("coverage")}


def read_attempts(project_id: str, day: date) -> tuple[list[dict[str, Any]] | None, str | None,
                                                      dict[str, Any], list[dict[str, Any]]]:
    """``(day attempts, reason, details, every record)``; attempts are ``None`` with a reason."""
    path = _central(project_id) / "state" / "ci_runs.ndjson"
    if not path.exists():
        return None, CI_RUNS_MISSING, {}, []
    try:
        records = list(ci_runs.existing_records(path).values())
    except (OSError, ValueError) as exc:
        return None, CI_RUNS_UNREADABLE, {"error": f"{type(exc).__name__}: {str(exc)[:120]}"}, []
    reason, details = _beacon_gap(project_id, day)
    if reason is not None:
        return None, reason, details, records
    attempts = [record for record in records if record["day"] == day.isoformat()]
    return attempts, None, details, records


def _population(attempts: list[dict[str, Any]], extra: dict[str, Any]) -> dict[str, Any]:
    unknown = {name: sum(1 for item in attempts if item[name]["value"] is None)
               for name in ci_runs.FIELDS}
    return {"attempts": len(attempts), "population": "pull_request completed attempts of the UTC day",
            "unknown_fields": {name: count for name, count in unknown.items() if count}, **extra}


def _wall(attempts: list[dict[str, Any]], q: float, metric_id: str, base: dict[str, Any]) -> ScalarMetric:
    firsts = [item for item in attempts if item["run_attempt"] == 1]
    samples = [float(item["wall_seconds"]["value"]) for item in firsts
               if item["conclusion"]["value"] == "success" and item["wall_seconds"]["value"] is not None]
    blind = [item for item in firsts
             if item["conclusion"]["value"] is None
             or (item["conclusion"]["value"] == "success" and item["wall_seconds"]["value"] is None)]
    details = {**base, "population_rule": "conclusion == success and run_attempt == 1",
               "samples": samples[:SAMPLES_CAP], "unknown_attempts": len(blind)}
    if len(samples) > SAMPLES_CAP:
        details["samples_truncated"] = True
    if blind:
        return ScalarMetric(None, source=SOURCE, sample_size=len(samples), details=details,
                            unknown_reason=f"wall_unknown_for_{len(blind)}_attempts")
    if not samples:
        return ScalarMetric(None, source=SOURCE, details=details,
                            unknown_reason="no_green_first_attempts")
    return ScalarMetric(baseline.quantile(samples, q), source=SOURCE, sample_size=len(samples),
                        details=details)


def _critical(attempts: list[dict[str, Any]], base: dict[str, Any]) -> ScalarMetric:
    names = [item["critical_path_job"]["value"]["name"] for item in attempts
             if item["critical_path_job"]["value"] is not None]
    blind = len(attempts) - len(names)
    counts = Counter(names)
    top = min(counts, key=lambda name: (-counts[name], name)) if counts else None
    details = {**base, "job": top, "job_attempts": counts[top] if top else 0,
               "counts": dict(sorted(counts.items())), "tie_rule": "name that sorts first",
               "unknown_attempts": blind}
    if blind:
        return ScalarMetric(None, source=SOURCE, sample_size=len(names), details=details,
                            unknown_reason=f"critical_path_unknown_for_{blind}_attempts")
    return ScalarMetric(counts[top] / len(attempts), source=SOURCE, sample_size=len(attempts),
                        details=details)


def _red(attempts: list[dict[str, Any]], base: dict[str, Any]) -> ScalarMetric:
    values = [item["conclusion"]["value"] for item in attempts]
    red = sum(1 for value in values if value in RED)
    unknown = sum(1 for value in values if value is None)
    other = Counter(value for value in values if value is not None and value not in RED
                    and value != "success")
    total = len(attempts)
    details = {**base, "red": red, "green": values.count("success"), "unknown_attempts": unknown,
               "other_conclusions": dict(sorted(other.items())),
               "bounds": [red / total, (red + unknown) / total]}
    if unknown:
        return ScalarMetric(None, source=SOURCE, sample_size=total, details=details,
                            unknown_reason=f"conclusion_unknown_for_{unknown}_attempts")
    return ScalarMetric(red / total, source=SOURCE, sample_size=total, details=details)


def _retry(attempts: list[dict[str, Any]], base: dict[str, Any]) -> ScalarMetric:
    known = [item for item in attempts if item["retry_pass_tests"]["value"] is not None]
    blind = len(attempts) - len(known)
    passed = sum(1 for item in known if item["retry_pass_tests"]["value"])
    details = {**base, "attempts_with_retry_pass": passed, "unknown_attempts": blind,
               "unknown_reasons": dict(sorted(Counter(
                   item["retry_pass_tests"]["unknown_reason"] for item in attempts
                   if item["retry_pass_tests"]["value"] is None).items()))}
    if blind:
        return ScalarMetric(None, source=SOURCE, sample_size=len(known), details=details,
                            unknown_reason=f"retry_pass_unknown_for_{blind}_attempts")
    return ScalarMetric(passed / len(attempts), source=SOURCE, sample_size=len(attempts),
                        details=details)


def attempt_metrics(project_id: str, day: date) -> dict[str, ScalarMetric]:
    """The five attempt metrics that need only ``ci_runs.ndjson`` (all but the repair rounds)."""
    attempts, reason, extra, _records = read_attempts(project_id, day)
    if attempts is None:
        return _all_unknown(reason, **extra)
    if not attempts:
        return _all_unknown(NO_ATTEMPTS, **extra)
    base = _population(attempts, extra)
    return {WALL_P50: _wall(attempts, 0.5, WALL_P50, base),
            WALL_P90: _wall(attempts, 0.9, WALL_P90, base),
            CRITICAL_SHARE: _critical(attempts, base),
            RED_SHARE: _red(attempts, base),
            RETRY_SHARE: _retry(attempts, base)}


# --- red-CI repair rounds ----------------------------------------------------


def _pr_number(value: Any) -> int | None:
    text = str(value).strip().lstrip("#") if isinstance(value, (str, int)) else ""
    return int(text) if text.isdigit() and int(text) > 0 else None


def _round_dispatches(central: Path, project_id: str) -> dict[str, dict[str, Any]]:
    """Round dispatch ids of the project with their ``created_at`` and ``pr_ref`` (read-only)."""
    uri = f"file:{central / 'state' / DB_NAME}?mode=ro"
    with sqlite3.connect(uri, uri=True) as db:
        rows = db.execute("SELECT dispatch_id, created_at, pr_ref FROM dispatches "
                          "WHERE project_id = ?", (project_id,)).fetchall()
    return {row[0]: {"created_at": row[1], "pr_ref": row[2]} for row in rows}


def _receipts(central: Path, project_id: str) -> tuple[dict[str, dict[str, Any]], int]:
    """Per dispatch id: ``fired_at`` (``dispatch_started``) and ``pr_id``; plus unreadable line count."""
    found: dict[str, dict[str, Any]] = {}
    bad = 0
    path = central / "state" / RECEIPTS_NAME
    if not path.exists():
        return found, bad
    with path.open(encoding="utf-8") as source:
        for line in source:
            if "dispatch_id" not in line:
                continue
            try:
                receipt = json.loads(line)
            except ValueError:
                bad += 1
                continue
            dispatch = receipt.get("dispatch_id") if isinstance(receipt, dict) else None
            if not isinstance(dispatch, str) or receipt.get("project_id", project_id) != project_id:
                continue
            entry = found.setdefault(dispatch, {})
            if receipt.get("event_type") == "dispatch_started":
                entry["fired_at"] = receipt.get("timestamp")
            if _pr_number(receipt.get("pr_id")):
                entry["pr_id"] = _pr_number(receipt["pr_id"])
    return found, bad


def round_facts(project_id: str) -> tuple[dict[str, dict[str, Any]], str | None, dict[str, Any]]:
    """``{round dispatch id: {pr, fired_at}}`` from the dispatch records, or ``(.., reason, ..)``."""
    central = _central(project_id)
    if not (central / "state" / DB_NAME).exists():
        return {}, DISPATCH_MISSING, {}
    try:
        rows = _round_dispatches(central, project_id)
        receipts, bad = _receipts(central, project_id)
    except (OSError, sqlite3.Error, ValueError) as exc:
        return {}, DISPATCH_UNREADABLE, {"error": f"{type(exc).__name__}: {str(exc)[:120]}"}
    facts: dict[str, dict[str, Any]] = {}
    for dispatch, row in rows.items():
        match = ROUND_ID.fullmatch(dispatch)
        if match is None:
            continue
        parent = match.group(1)
        chain = [(row["pr_ref"], None), (None, receipts.get(dispatch, {}).get("pr_id")),
                 (rows.get(parent, {}).get("pr_ref"), None),
                 (None, receipts.get(parent, {}).get("pr_id"))]
        prs = [_pr_number(ref) or pr for ref, pr in chain if _pr_number(ref) or pr]
        fired = parse_timestamp(receipts.get(dispatch, {}).get("fired_at")) or parse_timestamp(row["created_at"])
        facts[dispatch] = {"pr": prs[0] if prs else None, "fired_at": fired}
    return facts, None, {"receipt_lines_unreadable": bad}


def _completed_at(record: dict[str, Any]) -> datetime | None:
    start, wall = parse_timestamp(record["run_started_at"]), record["wall_seconds"]["value"]
    return start + timedelta(seconds=wall) if start is not None and wall is not None else None


def _red_head(records: list[dict[str, Any]], pr: int, fired: datetime) -> tuple[str | None, str | None]:
    """``(head, None)`` for a head with a red attempt before ``fired``, ``(None, why)`` otherwise.

    ``why`` is ``"green"`` when the latest completed head had no red attempt (not a CI repair)
    and a reason name when the head cannot be linked (unknown).
    """
    mine = [item for item in records if item["pr_id"] == pr
            and parse_timestamp(item["run_started_at"]) <= fired]
    if any(_completed_at(item) is None for item in mine):
        return None, "attempt_time_unknown"
    done = [(item, _completed_at(item)) for item in mine]
    done = [(item, stamp) for item, stamp in done if stamp <= fired]
    if not done:
        return None, "no_head_before_fire"
    head = max(done, key=lambda pair: pair[1])[0]["head_sha"]
    outcomes = [item["conclusion"]["value"] for item, _ in done if item["head_sha"] == head]
    if any(value in RED for value in outcomes):
        return head, None
    return (None, "head_conclusion_unknown") if None in outcomes else (None, "green")


def _seat_state(ledger: Any, project_id: str, pr: int, head: str, seats: frozenset,
                fired: datetime) -> str:
    """``fail``, ``clear`` (every seat passed), or ``incomplete``, from lines recorded by ``fired``.

    An unreadable PR is incomplete; so is a line on the head whose ``recorded_at`` cannot be read.
    """
    if unreadable_text(ledger, pr):
        return "incomplete"
    on_head = [line for line in ledger.for_pr(project_id, pr) if line.head_sha == head]
    stamped = [(line, parse_timestamp(line.recorded_at)) for line in on_head]
    lines = [line for line, stamp in stamped if stamp is not None and stamp <= fired]
    if any(stamp is None for _line, stamp in stamped) and not any(l.verdict == "fail" for l in lines):
        return "incomplete"
    if any(line.verdict == "fail" for line in lines):
        return "fail"
    return "clear" if seats <= {line.seat for line in lines} else "incomplete"


def repair_rounds(project_id: str, day: date, merged: list[int]) -> ScalarMetric:
    """``ci_red_repair_rounds_per_merged_pr`` over the day's merged PR numbers ``merged``."""
    _attempts, reason, extra, records = read_attempts(project_id, day)
    if reason is not None:
        return _unknown(REPAIR_ROUNDS, reason, **extra)
    facts, reason, extra = round_facts(project_id)
    if reason is not None:
        return _unknown(REPAIR_ROUNDS, reason, **extra)
    try:
        ledger = read_ledger(ledger_path(_central(project_id) / "state" / "review_gates"))
        seats = ledger_seat_gates()
        ledger_error = None
    except (RoundLedgerError, OSError, ValueError) as exc:
        ledger, seats, ledger_error = None, frozenset(), f"{type(exc).__name__}: {str(exc)[:120]}"
    counted: list[str] = []
    review: list[str] = []
    unknown: dict[str, str] = {}
    for dispatch, fact in sorted(facts.items()):
        if fact["pr"] not in merged:
            continue
        if fact["fired_at"] is None:
            unknown[dispatch] = "fire_time_unknown"
            continue
        head, why = _red_head(records, fact["pr"], fact["fired_at"])
        if head is None:
            if why != "green":
                unknown[dispatch] = why
            continue
        if ledger is None:
            unknown[dispatch] = "round_ledger_unreadable"
            continue
        state = _seat_state(ledger, project_id, fact["pr"], head, seats, fact["fired_at"])
        if state == "clear":
            counted.append(dispatch)
        elif state == "fail":
            review.append(dispatch)
        else:
            unknown[dispatch] = "seat_evidence_incomplete"
    placed = {dispatch for dispatch, fact in facts.items() if fact["pr"] in merged}
    details = {**extra, "merged_prs": len(merged), "repair_rounds": sorted(counted),
               "review_rounds": sorted(review), "unknown_rounds": unknown,
               "rounds_without_pr": sorted(d for d, f in facts.items() if f["pr"] is None),
               "rounds_of_merged_prs": len(placed), "round_ledger_error": ledger_error,
               "population": "dispatches <dlv>-rN of the day's merged PRs"}
    if unknown:
        return ScalarMetric(None, source=SOURCE, sample_size=len(merged), details=details,
                            unknown_reason=f"repair_round_unattributed_{len(unknown)}")
    return ScalarMetric(len(counted) / len(merged), source=SOURCE, sample_size=len(merged),
                        details=details)
