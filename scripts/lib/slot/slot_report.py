"""``vnx slot report|note-turn``: read the heavy-run log (ADR-062, A2).

Opens neither the policy nor the store. A value that was not measured stays "not measured"; a
read that fails is exit 1 and never an empty result. Exit codes: 0 done, 1 read or write error, 2 usage.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import median

from slot.host_paths import default_paths
from slot.slot_advice import advice

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "slot_client"))
import vnx_heavy_run as client  # the contract of the log

RUN_FILE = re.compile(r"runs-([1-9][0-9]{3})-(0[1-9]|1[0-2])\.ndjson")
DAY_S = 86400  # how far a run reaches: the context around the window, and a run without start or end
OUTCOMES = ("ok", "failed", "signal", "not_started")
NUMBERS = ("waited_s", "duration_s", "cpu_s", "mem_peak_mb", "load1_max", "workers")
TEST_LINE = re.compile(r"(\d\d)-(\d\d) (\d\d):(\d\d):(\d\d) ((?:LIGHT-)?(?:START|DONE)) (\S+)(.*)")
CI_FILE = re.compile(r"local_ci_full_(\d{8}T\d{6}Z)_HEAD_([0-9a-fA-F]{7,40})\.log")


def _epoch(text):
    stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("time without zone")
    return stamp.timestamp()


def _day(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).date()


def _in_window(runs, since, until):
    return [r for r in runs if since <= _day(r["start"]) <= until]


def _records(path, valid):
    """(records, number of skipped lines). A missing month is empty; any other read error raises."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return [], 0
    out, skipped = [], 0
    for line in filter(None, raw.split(b"\n")):
        try:
            record = json.loads(line, parse_constant={}.__getitem__)  # NaN, Infinity: refused
            if not valid(record):
                raise ValueError("not a record")
            out.append(record)
        except (ValueError, TypeError, KeyError, AttributeError):  # counted and printed
            skipped += 1
    return out, skipped


def _valid_run(r):
    if type(r["v"]) is not int or r["v"] != 1 or any(name not in r for name in client.FIELDS[r["event"]]):
        return False
    _epoch(r["at"])
    return (all(r.get(n) is None or type(r.get(n)) in (int, float) for n in NUMBERS)
            and isinstance(r["run_id"], str) and isinstance(r["project"], str)
            and r["profile"] in client.PROFILES + ("unknown",) and r["wait_reason"] in client.WAIT_REASONS + (None,)
            and (r["head"] is None or isinstance(r["head"], str))
            and (r["event"] == "start" or r["outcome"] in OUTCOMES))


def _stamped(*names):
    """Validator for a turn record: version 1, a time and the named strings."""
    def valid(r):
        _epoch(r["at"])
        return r["v"] == 1 and all(isinstance(r[n], str) for n in names)
    return valid


def _months(log_dir, prefix, since, until, valid):
    first, last = since.year * 12 + since.month - 1, until.year * 12 + until.month - 1
    out, skipped = [], 0
    for number in range(first, last + 1):
        records, bad = _records(log_dir / ("%s-%04d-%02d.ndjson" % (prefix, number // 12, number % 12 + 1)), valid)
        out, skipped = out + records, skipped + bad
    return out, skipped


def read_runs(log_dir, since, until):
    """(runs that began in the window, skipped lines).

    The skipped lines are those of every month file read, also the month of a context day.
    """
    if not log_dir.is_dir():
        raise OSError("log directory is missing: %s" % log_dir)
    records, skipped = _months(log_dir, "runs", since, until, _valid_run)
    pairs = {}
    for record in records:
        pairs.setdefault((record["project"], record["run_id"]), {}).setdefault(record["event"], record)
    runs = []
    for pair in pairs.values():
        start, end = pair.get("start"), pair.get("end")
        run = dict.fromkeys(client.FIELDS["end"]) | dict(end or start, outcome=end["outcome"] if end else "unknown", no_start=start is None)
        run["end"] = _epoch(end["at"]) if end else None
        run["start"] = _epoch(start["at"]) if start else run["end"] - (end["duration_s"] or 0)
        run["source"] = "heavy"
        runs.append(run)
    return _in_window(runs, since, until), skipped


def first_recorded_day(log_dir, today):
    """Day of the earliest run up to today that is no trial run, or None when the log holds none."""
    if not log_dir.is_dir():
        raise OSError("log directory is missing: %s" % log_dir)
    matches = filter(None, map(RUN_FILE.fullmatch, os.listdir(log_dir)))
    months = [date(int(m.group(1)), int(m.group(2)), 1) for m in matches]
    if not months:
        return None
    # a day of margin: an end line alone puts the start at its end minus the duration
    runs, _ = read_runs(log_dir, min(months) - timedelta(seconds=DAY_S), today)
    return min((_day(r["start"]) for r in runs if r["profile"] != "trial"), default=None)


def _period(args, today):
    """(since, until, whether the search for a first recorded day found none)."""
    if args.since is not None:
        until = args.until or max(today, args.since)
        if until < args.since:
            raise ValueError("--until is before --since")
        return args.since, until, False
    first = first_recorded_day(args.log_dir, today)
    until = args.until or today
    return min(first or today, until), until, first is None


def _local_epoch(match, since, until):
    """The log has no year: take the one that puts the line in the window (or a day around it)."""
    day, month, hour, minute, second = map(int, match.groups()[:5])
    for year in range(until.year + 1, since.year - 2, -1):
        try:
            stamp = datetime(year, month, day, hour, minute, second)
        except ValueError:  # 29-02 outside a leap year, or no date at all
            continue
        if since - timedelta(1) <= stamp.date() <= until + timedelta(1):
            return stamp.timestamp()
    return None


def _split_test_log(spec):
    """(project, path) of a test-run log. A refusal never echoes the value."""
    form = "--test-run-log needs <project>=<file>"
    match = re.fullmatch(r"([^=]+)=(.+)", spec)
    if not match:
        raise ValueError(form)
    try:
        return _project(match.group(1)), match.group(2)
    except ValueError:
        raise ValueError(form) from None


def read_test_runs(path, since, until, project):
    """Builder test runs of one project. Weight and waiting time are not measured."""
    open_runs, runs = {}, []

    def add(start, end, outcome, profile, no_start=False):
        runs.append(dict.fromkeys(NUMBERS + ("head", "measure_ok"), None) | {
            "project": project, "profile": profile, "wait_reason": "unknown", "source": "test-log",
            "start": start, "end": end, "outcome": outcome, "no_start": no_start,
            "duration_s": None if end is None or no_start else end - start})

    for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
        match = TEST_LINE.match(line)
        at = match and _local_epoch(match, since, until)
        if at is None:
            continue
        kind, name, rest = match.group(6, 7, 8)
        rc = re.search(r"\brc=(\w+)", rest)
        profile = "test-round-light" if kind.startswith("LIGHT-") else "test-round"
        key = (profile, name)  # a light start pairs with a light end only
        if kind.endswith("START"):
            if key in open_runs:
                add(open_runs[key], None, "unknown", profile)
            open_runs[key] = at
            continue
        start = open_runs.pop(key, None)
        if not (rc and rc.group(1) == "yield"):
            outcome = "unknown" if not rc else "ok" if rc.group(1) == "0" else "failed"
            add(at if start is None else start, at, outcome, profile, start is None)
    for (profile, _), start in open_runs.items():
        add(start, None, "unknown", profile)
    return _in_window(runs, since, until)


def _may_be_one_run(test, heavy):
    """A guess by project, profile and time, as the two logs share no id."""
    if not (test["project"] == heavy["project"] and test["source"] == "test-log" and heavy["source"] == "heavy"
            and test["profile"] == "test-round"  # a light round runs beside heavy work, never as it
            and heavy["profile"] in ("gate", "test-round") and test["end"] is not None and heavy["end"] is not None
            and heavy["start"] <= test["end"] and test["start"] <= heavy["end"]):
        return False
    shared = min(test["end"], heavy["end"]) - max(test["start"], heavy["start"])
    return shared >= 0.9 * (test["end"] - test["start"])


def _start_unknown(run):
    """An end line alone without a duration: ``start`` then only holds the end."""
    return run["no_start"] and run["duration_s"] is None


def _may_have_overlapped(run, others):
    """For a run with an end and no proven overlap: whether a missing start or end leaves it open."""
    if _start_unknown(run):
        return True
    return any(o["end"] is None and run["start"] - DAY_S < o["start"] < run["end"]
               or _start_unknown(o) and run["start"] < o["end"] <= run["end"] + DAY_S for o in others)


def mark_neighbours(runs):
    """``next_to``: True (overlaps), None (may have overlapped: a start or end not known, or a possible double), False."""
    for run in runs:
        if run["end"] is None:
            run["next_to"] = None
            continue
        others = [o for o in runs if o is not run]
        across = [o for o in others if o["end"] is not None and o["start"] < run["end"] and run["start"] < o["end"]]
        double = [_may_be_one_run(run, o) or _may_be_one_run(o, run) for o in across]
        if not all(double):
            run["next_to"] = True
        else:
            run["next_to"] = None if double or _may_have_overlapped(run, others) else False


def _stats(values):
    known = [v for v in values if v is not None]
    return {"median": round(median(known), 3) if known else None, "max": max(known, default=None),
            "not_measured": len(values) - len(known)}


def _group(runs):
    reasons = sorted({r["wait_reason"] or "unknown" for r in runs if r["waited_s"] is not None})
    return {
        "runs": len(runs), "end_without_start": sum(r["no_start"] for r in runs),
        "outcomes": {o: sum(r["outcome"] == o for r in runs) for o in sorted({r["outcome"] for r in runs})},
        "waited_s": _stats([r["waited_s"] for r in runs]),
        "waited_s_by_reason": {w: _stats([r["waited_s"] for r in runs if (r["wait_reason"] or "unknown") == w
                                          and r["waited_s"] is not None]) for w in reasons},
        "duration_s": _stats([r["duration_s"] for r in runs]),
        "cpu_per_s": _stats([None if r.get("cpu_s") is None or not r["duration_s"] else r["cpu_s"] / r["duration_s"]
                             for r in runs]),
        "mem_peak_mb": _stats([r["mem_peak_mb"] if r["measure_ok"] is True else None for r in runs]),
        "load1_max": _stats([r["load1_max"] for r in runs])}


def summarise(runs):
    out = {}
    for project in sorted({r["project"] for r in runs}):
        mine = [r for r in runs if r["project"] == project]
        red = [r for r in mine if r["profile"] == "gate" and r["outcome"] == "failed"]
        out[project] = {
            "profiles": {p: _group([r for r in mine if r["profile"] == p])
                         for p in sorted({r["profile"] for r in mine})},
            "overlapped": sum(r["next_to"] is True for r in mine),
            "overlap_not_measured": sum(r["next_to"] is None for r in mine),
            "may_be_counted_twice": sum(any(_may_be_one_run(r, h) for h in mine) for r in mine),
            "red_gates": {label: sum(r["next_to"] is value for r in red)
                          for label, value in (("with_work", True), ("without_work", False), ("not_measured", None))}}
    return out


def red_then_green(runs, since, until):
    """(red gates of the window next to other work with only green later on that head, red gates that cannot be judged)."""
    by_start = sorted((r["start"], n, r) for n, r in enumerate(runs) if r["profile"] == "gate")
    gates = [r for _, _, r in by_start]
    count = unjudged = 0
    judged = _in_window(gates, since, until)
    for index, red in enumerate(gates):
        if red not in judged or red["outcome"] != "failed" or red["next_to"] is False:
            continue
        if red["next_to"] is None or not red["head"]:
            unjudged += 1
            continue
        later = [g["outcome"] for g in gates[index + 1:]
                 if g["project"] == red["project"] and g["head"] == red["head"]]
        count += bool(later) and all(o == "ok" for o in later)
    return count, unjudged


def _round_line(record):
    """A line of the review-round ledger. One with a ``kind`` is no verdict; an unknown kind is refused."""
    if record.get("kind") is not None:
        return record["kind"] in ("opened", "override")
    return bool(record["seat"] and record["head_sha"][:7]) and _epoch(record["recorded_at"]) is not None


def read_evidence(spec, since, until):
    """(project, heads of the second source in the window, skipped lines)."""
    match = re.fullmatch(r"([^=]+)=(rounds|local-ci):(.+)", spec)
    if not match:
        raise ValueError("--evidence needs <project>=rounds|local-ci:<path>")
    project, kind, path = match.groups()
    if kind == "rounds":
        os.stat(path)  # a missing file is an error here, not an empty month
        rows, skipped = _records(Path(path), _round_line)
        found = [(_epoch(r["recorded_at"]), r["head_sha"]) for r in rows if r.get("kind") is None]
    else:
        matches = filter(None, map(CI_FILE.fullmatch, os.listdir(path)))
        found, skipped = [(_epoch(m.group(1)), m.group(2)) for m in matches], 0
    return project, {head[:7].lower() for at, head in found if since <= _day(at) <= until}, skipped


def completeness(runs, specs, since, until):
    """A head of the window is missing only when the other side lacks it in the window and the day on either side."""
    day = timedelta(seconds=DAY_S)
    sources = {}
    for spec in specs:
        project, heads, skipped = read_evidence(spec, since, until)
        entry = sources.setdefault(project, [set(), set(), 0])
        entry[0] |= heads
        entry[1] |= read_evidence(spec, since - day, until + day)[1]
        entry[2] += skipped
    kept = _in_window(runs, since, until)
    out = {project: "completeness not measured" for project in {r["project"] for r in kept} - set(sources)}
    for project, (heads, around, skipped) in sources.items():
        mine = [r for r in kept if r["project"] == project and r["source"] == "heavy"]
        logged = {r["head"][:7] for r in mine if r["head"]}
        logged_around = {r["head"][:7] for r in runs
                         if r["project"] == project and r["source"] == "heavy" and r["head"]}
        out[project] = {"only_in_log": sorted(logged - around), "only_in_source": sorted(heads - logged_around),
                        "runs_without_head": sum(not r["head"] for r in mine), "skipped_source_lines": skipped}
    return out


def build_report(log_dir, since, until, today, test_log=None, evidence=()):
    last = min(until, today)
    day = timedelta(seconds=DAY_S)
    runs, skipped = read_runs(log_dir, since - day, until + day)  # context: overlap, later green, second source
    turns, bad_turns = _months(log_dir, "turns", since, until, _stamped("project"))
    turns = [t for t in turns if since <= _day(_epoch(t["at"])) <= until]
    if test_log is not None:
        project, path = _split_test_log(test_log)
        runs += read_test_runs(path, since - day, until + day, project)
    mark_neighbours(runs)
    count, not_judged = red_then_green(runs, since, until)
    kept = _in_window(runs, since, until)
    seen = [_day(r["start"]) for r in kept]
    days = max((last - min(seen)).days + 1, 0) if seen else 0
    return {"since": str(since), "until": str(until), "days_with_log": days,
            "skipped_lines": {"runs": skipped, "turns": bad_turns},
            "noted_turns": len(turns), "projects": summarise(kept),
            "red_then_green": {"count": count, "not_judged": not_judged},
            "completeness": completeness(runs, evidence, since, until),
            "advice": advice(kept, len(turns), days, count, not_judged)}


def _lines(value, indent=""):
    for key, item in value.items():
        label = indent + str(key).replace("_", " ")
        if isinstance(item, dict) and set(item) == {"median", "max", "not_measured"}:
            figures = ["not measured" if item[n] is None else item[n] for n in ("median", "max")]
            yield "%s: median %s, max %s, not measured %d" % (label, *figures, item["not_measured"])
        elif isinstance(item, dict):
            yield label + ":"
            yield from _lines(item, indent + "  ")
        else:
            words = {None: "not measured", True: "yes", False: "no"}
            yield "%s: %s" % (label, words[item] if item is None or isinstance(item, bool) else item)


def _append(log_dir, prefix, record):
    """One record in one write."""
    path = log_dir / ("%s-%s.ndjson" % (prefix, record["at"][:7]))
    line = ("\n" + json.dumps(record, allow_nan=False, separators=(",", ":")) + "\n").encode("ascii")
    mask = os.umask(0)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o660)
    finally:
        os.umask(mask)
    try:
        if os.write(fd, line) != len(line):
            raise OSError("short write")
    finally:
        os.close(fd)


def _project(name):
    if not client.PROJECT.fullmatch(name) or client.KEY_LIKE.search(name):
        raise ValueError("not a valid project id")  # never echoed: it may be a secret
    return name


def _parser():
    parser = argparse.ArgumentParser(prog="vnx slot")
    commands = parser.add_subparsers(dest="command", required=True)
    report = commands.add_parser("report")
    report.add_argument("--since", type=date.fromisoformat)
    report.add_argument("--until", type=date.fromisoformat)
    report.add_argument("--json", action="store_true")
    report.add_argument("--test-run-log")
    report.add_argument("--evidence", action="append", default=[])
    commands.add_parser("note-turn").add_argument("project")
    for command in commands.choices.values():
        command.add_argument("--log-dir", type=Path, default=default_paths("darwin")[0])
    return parser


def main(argv, out=print, today=None):
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:
        return exc.code
    try:
        if args.command == "note-turn":
            at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            _append(args.log_dir, "turns", {"v": 1, "at": at, "project": _project(args.project)})
            out("turn noted")
        else:
            today = today or datetime.now(timezone.utc).date()
            since, until, nothing = _period(args, today)
            report = build_report(args.log_dir, since, until, today, args.test_run_log, args.evidence)
            note = ["no runs recorded yet"] if nothing else []
            out(json.dumps(report, indent=2) if args.json else "\n".join([*note, *_lines(report)]))
    except (OSError, ValueError) as exc:
        print("vnx slot %s: %s" % (args.command, exc), file=sys.stderr)
        return 1 if isinstance(exc, OSError) else 2
    return 0
