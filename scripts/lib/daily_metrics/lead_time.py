"""Where the hours of a project went. Each moment counts once; what was not measured is named, never 0."""
from __future__ import annotations

import json
import statistics
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from daily_metrics.sources.ci_attempts import _pr_number
from receipt_outcome import is_foreign_project

SILENT = timedelta(hours=1)
EVENTS = ("dispatch_started", "dispatch_finished", "review_gate_request", "review_gate_result")


def parse_time(value: Any) -> datetime | None:
    """An aware UTC time; no zone means UTC; anything else is ``None``."""
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except (ValueError, AttributeError):  # vnx-silent-except: the caller counts the line as unreadable
        return None
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def _take(ledger: dict, line: dict, stamp: datetime) -> None:
    """File one event line; a line without its key fields counts as unreadable."""
    event = line["event_type"]
    if event.startswith("dispatch_"):
        dispatch = line.get("dispatch_id")
        attempt = 1 if line.get("attempt") is None else line["attempt"]
        if not isinstance(dispatch, str) or not dispatch or type(attempt) is not int or attempt < 1:
            ledger["unreadable"] += 1
        elif event == "dispatch_started":
            ledger["starts"].setdefault((dispatch, attempt), stamp)
        else:
            ledger["finishes"][(dispatch, attempt)] = stamp
        return
    pr = _pr_number(line.get("pr_number")) or _pr_number(line.get("pr_id")) or line.get("pr_id")
    gate = line.get("gate")
    if not pr or not isinstance(pr, (int, str)) or not isinstance(gate, str) or not gate:
        ledger["unreadable"] += 1
        return
    ledger["requests" if event == "review_gate_request" else "results"][(pr, gate)].append(stamp)


def read_ledger(path: Path, project_id: str) -> dict[str, Any]:
    """Stream the receipts; only lines that name one of :data:`EVENTS` are parsed."""
    ledger: dict[str, Any] = {"starts": {}, "finishes": {}, "unreadable": 0, "first": None,
                              "requests": defaultdict(list), "results": defaultdict(list)}
    with open(path, "rb") as source:
        for raw in source:
            wanted = any(name.encode() in raw for name in EVENTS)
            if not wanted and ledger["first"] is not None:
                continue
            try:
                line = json.loads(raw) if raw.endswith(b"\n") else None
            except ValueError:
                line = None
            if not isinstance(line, dict):
                ledger["unreadable"] += wanted
                continue
            stamp = parse_time(line.get("timestamp"))
            ledger["first"] = ledger["first"] or stamp
            if line.get("event_type") not in EVENTS or is_foreign_project(line, project_id):
                continue
            if stamp:
                _take(ledger, line, stamp)
            ledger["unreadable"] += stamp is None
    return ledger


def rounds(ledger: dict) -> tuple[list, list, list]:
    """``(paired (dispatch, begin, end), starts without finish, finish-before-start)``."""
    paired, open_starts, backwards = [], [], []
    for key, begin in ledger["starts"].items():
        end = ledger["finishes"].get(key)
        if end is None:
            open_starts.append((key[0], begin))
        elif end < begin:
            backwards.append((key[0], begin))
        else:
            paired.append((key[0], begin, end))
    return paired, open_starts, backwards


def reviews(ledger: dict) -> tuple[list, list]:
    """``(paired (begin, end), requests without result (pr, gate, time))``."""
    paired, unanswered = [], []
    for pair, requests in ledger["requests"].items():
        requests, results = sorted(requests), sorted(ledger["results"].get(pair, []))
        for index, begin in enumerate(requests):
            limit = requests[index + 1] if index + 1 < len(requests) else None
            found = next((r for r in results if r >= begin and (limit is None or r <= limit)), None)
            if found is None:
                unanswered.append((*pair, begin))
            else:
                paired.append((begin, found))
    return paired, unanswered


def merge(spans: list, lo: datetime, hi: datetime) -> list:
    """The union of ``spans`` cut to ``[lo, hi]``, sorted and disjoint."""
    out: list = []
    for begin, end in sorted((max(b, lo), min(e, hi)) for b, e in spans if max(b, lo) < min(e, hi)):
        if out and begin <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((begin, end))
    return out


def total(spans: list) -> timedelta:
    return sum((end - begin for begin, end in spans), timedelta())


def partition(builder: list, review: list, lo: datetime, hi: datetime) -> dict[str, Any]:
    """The four parts of the window in seconds, and the silent gaps."""
    built, busy = merge(builder, lo, hi), merge(builder + review, lo, hi)
    edges = [lo, *(edge for span in busy for edge in span), hi]
    gaps = [(a, b) for a, b in zip(edges[::2], edges[1::2]) if b > a]
    silent = [gap for _, gap in sorted((g[0] - g[1], g) for g in gaps if g[1] - g[0] > SILENT)]
    parts = {"builder": total(built), "review": total(busy) - total(built),
             "silent_over_1h": total(silent), "short_gaps": total(gaps) - total(silent)}
    return {"seconds": {name: value.total_seconds() for name, value in parts.items()},
            "silent_gaps": {"count": len(silent), "longest": [
                {"from": a.isoformat(), "to": b.isoformat(), "seconds": (b - a).total_seconds()}
                for a, b in silent[:3]]}}


def questions(lines: list, lo: datetime, hi: datetime) -> dict[str, Any]:
    """The inbox points asked in ``[lo, hi]``; ``lines`` are validated ledger lines."""
    asked, answered, closed = {}, {}, {}
    for line in lines:
        kind, point = line["kind"], line.get("point_id")
        if kind == "opened" and lo <= parse_time(line["asked_at"]) <= hi:
            asked.setdefault(point, parse_time(line["asked_at"]))
        elif kind == "answer":
            answered.setdefault(point, parse_time(line["ts"]))
        elif kind == "closed":
            closed.setdefault(point, (line["uitkomst"], parse_time(line["ts"])))
    for point, (outcome, stamp) in closed.items():
        if outcome == "beantwoord":
            answered.setdefault(point, stamp)
    done = [point for point in asked if point in answered]
    hours = [(answered[p] - asked[p]).total_seconds() for p in done if answered[p] >= asked[p]]
    return {"asked": len(asked), "answered": len(done),
            "still_open": sum(1 for p in asked if p not in answered and p not in closed),
            "median_seconds_to_answer": statistics.median(hours) if hours else None,
            "max_seconds_to_answer": max(hours, default=None),
            "answered_before_asked": len(done) - len(hours),
            "note": "does not measure whether the work waited for an answer"}


def _not_measured(ledger: dict, open_starts: list, backwards: list, unanswered: list,
                  since: datetime | None, lo: Any, hi: Any) -> list:
    """Every gap in the measurement with its number; entries of 0 are left out."""
    def named(rows: list) -> list:
        return [f"{name} at {t.isoformat()}" for name, t in rows
                if (lo is None or t >= lo) and (hi is None or t <= hi)]

    early = ledger["first"] is not None and since is not None and since < ledger["first"]
    listed = {"starts_without_finish": named(open_starts), "finish_before_start": named(backwards),
              "requests_without_result": named([(f"PR {pr} {gate}", t) for pr, gate, t in unanswered])}
    counts = {"finishes_without_start": len(set(ledger["finishes"]) - set(ledger["starts"])),
              "unreadable_lines": ledger["unreadable"],
              "hours_before_first_ledger_line": (ledger["first"] - since).total_seconds() / 3600 if early else 0}
    return ([{"reason": r, "count": len(items), "items": items[:5]} for r, items in listed.items() if items]
            + [{"reason": r, "count": count} for r, count in counts.items() if count])


def measure(ledger: dict, *, since: datetime | None = None,
            until: datetime | None = None) -> dict[str, Any]:
    """The report; ``reason`` is set instead of hours when no paired round is in the window."""
    paired, open_starts, backwards = rounds(ledger)
    reviewed, unanswered = reviews(ledger)
    lo = since or min((b for _d, b, _e in paired), default=None)
    hi = until or max((e for _d, _b, e in paired), default=None)
    builder = [(b, e) for _d, b, e in paired]
    result = {"reason": None, "not_measured": _not_measured(
        ledger, open_starts, backwards, unanswered, since, lo, hi)}
    if lo is None or hi is None or not merge(builder, lo, hi):
        result["reason"] = "no paired round (dispatch_started with dispatch_finished) in the window"
        return result
    result.update(window={"from": lo.isoformat(), "to": hi.isoformat()},
                  window_seconds=(hi - lo).total_seconds(), **partition(builder, reviewed, lo, hi))
    return result
