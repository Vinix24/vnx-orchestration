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

import config_registry
from slot.host_paths import default_paths

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "slot_client"))
import vnx_heavy_run as client  # the contract of the log

SINCE = date(2027, 1, 4)
TURN_REASONS = ("other_project", "load", "operating_turn")
OUTCOMES = ("ok", "failed", "signal", "not_started")
NUMBERS = ("waited_s", "duration_s", "cpu_s", "mem_peak_mb", "load1_max", "workers")
TEST_LINE = re.compile(r"(\d\d)-(\d\d) (\d\d):(\d\d):(\d\d) (START|DONE) (\S+)(.*)")
CI_FILE = re.compile(r"local_ci_full_(\d{8}T\d{6}Z)_HEAD_([0-9a-fA-F]{7,40})\.log")


def _epoch(text):
    stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("time without zone")
    return stamp.timestamp()


def _day(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).date()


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
    """(runs that began in the window, skipped lines)."""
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
        if since <= _day(run["start"]) <= until:
            runs.append(run)
    return runs, skipped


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


def read_test_runs(path, since, until):
    """Builder test runs of vnx-dev. Weight and waiting time are not measured."""
    open_runs, runs = {}, []

    def add(start, end, outcome, no_start=False):
        runs.append(dict.fromkeys(NUMBERS + ("head", "measure_ok"), None) | {
            "project": "vnx-dev", "profile": "test-round", "wait_reason": "unknown", "source": "test-log",
            "start": start, "end": end, "outcome": outcome, "no_start": no_start,
            "duration_s": None if end is None or no_start else end - start})

    for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
        match = TEST_LINE.match(line)
        at = match and _local_epoch(match, since, until)
        if at is None:
            continue
        kind, name, rest = match.group(6, 7, 8)
        rc = re.search(r"\brc=(\w+)", rest)
        if kind == "START":
            if name in open_runs:
                add(open_runs[name], None, "unknown")
            open_runs[name] = at
            continue
        start = open_runs.pop(name, None)
        if not (rc and rc.group(1) == "yield"):
            outcome = "unknown" if not rc else "ok" if rc.group(1) == "0" else "failed"
            add(at if start is None else start, at, outcome, start is None)
    for start in open_runs.values():
        add(start, None, "unknown")
    return [r for r in runs if since <= _day(r["start"]) <= until]


def _same_gate(test, heavy):
    """True when at least nine tenths of the test run lie within one heavy vnx-dev record."""
    return test["end"] is not None and any(
        h["project"] == "vnx-dev" and h["end"] is not None
        and h["start"] <= test["end"] and test["start"] <= h["end"]
        and min(test["end"], h["end"]) - max(test["start"], h["start"]) >= 0.9 * (test["end"] - test["start"])
        for h in heavy)


def mark_neighbours(runs):
    """``next_to``: True (overlaps), None (a run without an end may have overlapped), False."""
    for run in runs:
        others = [o for o in runs if o is not run]
        if run["end"] is None:
            run["next_to"] = None
        elif any(o["end"] is not None and o["start"] < run["end"] and run["start"] < o["end"] for o in others):
            run["next_to"] = True
        else:
            open_before = any(o["end"] is None and run["start"] - 86400 < o["start"] < run["end"] for o in others)
            run["next_to"] = None if open_before else False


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
            "red_gates": {label: sum(r["next_to"] is value for r in red)
                          for label, value in (("with_work", True), ("without_work", False), ("not_measured", None))}}
    return out


def red_then_green(runs):
    """(red gates next to other work with only green later on that head, red gates that cannot be judged)."""
    gates = sorted((r for r in runs if r["profile"] == "gate"), key=lambda r: r["start"])
    count = unjudged = 0
    for index, red in enumerate(gates):
        if red["outcome"] != "failed" or red["next_to"] is False:
            continue
        if red["next_to"] is None or not red["head"]:
            unjudged += 1
            continue
        later = [g["outcome"] for g in gates[index + 1:]
                 if g["project"] == red["project"] and g["head"] == red["head"]]
        count += bool(later) and all(o == "ok" for o in later)
    return count, unjudged


def _limit(name):
    return int(config_registry.get(name))


def advice(runs, turns, days):
    """The three rules, each True, False or None (not measured), and the verdict."""
    heavy = [r for r in runs if r["source"] == "heavy"]
    weekly = round(turns * 7 / days, 2) if turns and days else None
    rule_a = None if weekly is None else weekly >= _limit("VNX_SLOT_REPORT_TURNS_PER_WEEK")
    longest, gap = None, not heavy
    for project in {r["project"] for r in heavy}:
        mine = [r for r in heavy if r["project"] == project and r["waited_s"] is not None]
        gap = gap or not mine
        waits = [r["waited_s"] for r in mine if r["wait_reason"] in TURN_REASONS]
        if waits:
            longest = max(longest or 0, round(median(waits) / 60, 2))
    over = longest is not None and longest > _limit("VNX_SLOT_REPORT_WAIT_MINUTES")
    rule_b = True if over else None if gap else False
    count, unjudged = red_then_green(runs)
    enough = count >= _limit("VNX_SLOT_REPORT_RED_THEN_GREEN")
    rule_c = True if enough else None if unjudged or not any(r["profile"] == "gate" for r in runs) else False
    rules = {"turns_per_week": (weekly, rule_a), "median_wait_minutes": (longest, rule_b),
             "red_then_green": (count, rule_c)}
    gates = [r for r in runs if r["profile"] == "gate"]
    missing = ["%s %d of %d" % (what, have, need) for what, have, need in (
        ("days", days, _limit("VNX_SLOT_REPORT_MIN_DAYS")), ("gates", len(gates), _limit("VNX_SLOT_REPORT_MIN_GATES")),
        ("projects with gates", len({r["project"] for r in gates}), 2)) if have < need]
    answers = [answer for _, answer in rules.values()]
    if not missing and True in answers:
        verdict = "go on to part B"
    elif not missing and None not in answers:
        verdict = "stop at part A"
    else:
        missing += ["rule %s not measured" % name for name, (_, answer) in rules.items() if answer is None]
        verdict = "not enough data: " + ", ".join(missing)
    return {"rules": {name: {"value": v, "holds": h} for name, (v, h) in rules.items()}, "verdict": verdict}


def read_evidence(spec, since, until):
    """(project, heads of the second source in the window, skipped lines)."""
    match = re.fullmatch(r"([^=]+)=(rounds|local-ci):(.+)", spec)
    if not match:
        raise ValueError("--evidence needs <project>=rounds|local-ci:<path>")
    project, kind, path = match.groups()
    if kind == "rounds":
        os.stat(path)  # a missing file is an error here, not an empty month
        rows, skipped = _records(Path(path), lambda r: bool(r["seat"] and r["head_sha"][:7])
                                 and _epoch(r["recorded_at"]) is not None)
        found = [(_epoch(r["recorded_at"]), r["head_sha"]) for r in rows]
    else:
        matches = filter(None, map(CI_FILE.fullmatch, os.listdir(path)))
        found, skipped = [(_epoch(m.group(1)), m.group(2)) for m in matches], 0
    return project, {head[:7].lower() for at, head in found if since <= _day(at) <= until}, skipped


def completeness(runs, specs, since, until):
    sources = {}
    for spec in specs:
        project, heads, skipped = read_evidence(spec, since, until)
        entry = sources.setdefault(project, [set(), 0])
        entry[0] |= heads
        entry[1] += skipped
    out = {project: "completeness not measured" for project in {r["project"] for r in runs} - set(sources)}
    for project, (heads, skipped) in sources.items():
        mine = [r for r in runs if r["project"] == project and r["source"] == "heavy"]
        logged = {r["head"][:7] for r in mine if r["head"]}
        out[project] = {"only_in_log": sorted(logged - heads), "only_in_source": sorted(heads - logged),
                        "runs_without_head": sum(not r["head"] for r in mine), "skipped_source_lines": skipped}
    return out


def build_report(log_dir, since, until, today, test_log=None, evidence=()):
    last = min(until, today)
    runs, skipped = read_runs(log_dir, since, until)
    turns, bad_turns = _months(log_dir, "turns", since, until, _stamped("project"))
    turns = [t for t in turns if since <= _day(_epoch(t["at"])) <= until]
    if test_log:
        runs += [t for t in read_test_runs(test_log, since, until) if not _same_gate(t, runs)]
    mark_neighbours(runs)
    seen = [_day(r["start"]) for r in runs]
    days = max((last - min(seen)).days + 1, 0) if seen else 0
    return {"since": str(since), "until": str(until), "days_with_log": days,
            "skipped_lines": {"runs": skipped, "turns": bad_turns},
            "noted_turns": len(turns), "projects": summarise(runs),
            "completeness": completeness(runs, evidence, since, until), "advice": advice(runs, len(turns), days)}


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
    report.add_argument("--since", type=date.fromisoformat, default=SINCE)
    report.add_argument("--until", type=date.fromisoformat)
    report.add_argument("--json", action="store_true")
    report.add_argument("--test-run-log")
    report.add_argument("--evidence", action="append", default=[])
    commands.add_parser("note-turn").add_argument("project")
    for command in commands.choices.values():
        command.add_argument("--log-dir", type=Path, default=default_paths("darwin")[0])
    return parser


def main(argv, out=print):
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
            today = datetime.now(timezone.utc).date()
            until = args.until or max(today, args.since)
            if until < args.since:
                raise ValueError("--until is before --since")
            report = build_report(args.log_dir, args.since, until, today, args.test_run_log, args.evidence)
            out(json.dumps(report, indent=2) if args.json else "\n".join(_lines(report)))
    except (OSError, ValueError) as exc:
        print("vnx slot %s: %s" % (args.command, exc), file=sys.stderr)
        return 1 if isinstance(exc, OSError) else 2
    return 0
