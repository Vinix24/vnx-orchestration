#!/usr/bin/env python3
"""Monthly calibration record per seat, comparable only like with like (ADR-103, I4b).

``report`` prints, per month and seat, the credited detections, wrong diagnoses, false alarms,
unadjudicated findings, outcome counts, tokens and duration, and compares each month with the one
before only when dataset digest and scorer version are equal, the gate-prompt digest of every shared
completed case-repeat item is equal and every seat completed at least ``--min-completed`` of its planned runs. The comparison runs on the case-repeat
items completed in both months; the others are listed per seat with their outcome.
``deliver --month`` writes ``<state dir>/review_calibration/monthly/<month>.json`` and opens one
inbox point per month on the status channel; counts, pending items and (for the current month) the
resume lines are in the record and in ``report``. It reads the run ledger and the claims and writes nothing else.
Exit 0: done. Exit 1: refused. Exit 2: internal error.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import re
import shlex
import subprocess
import sys
from datetime import date
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SCRIPTS / "lib"))
import review_calibration_run as rcr  # noqa: E402
import review_calibration_score as rcsc  # noqa: E402
from atomic_io import atomic_write_json  # noqa: E402

MIN_COMPLETED = 0.8  # share of planned case-repeat runs a seat must complete to be comparable
FAILED = ("timeout", "provider_error", "malformed", "empty")
REFUSED = ("quota_refused", "budget_refused")
UNAVAILABLE = "calibration data unavailable"
MONTH = re.compile(r"\d{4}-\d{2}")


def outcome_class(outcome) -> str:
    if outcome == "completed":
        return "completed"
    return "failed" if outcome in FAILED else "refused" if outcome in REFUSED else "unknown"


def calibration(state_dir: Path, weeks: int) -> dict:
    """seat -> month -> {contradictions, raised_to_blocking}, or {} when the K2 report gives nothing."""
    proc = subprocess.run([sys.executable, str(SCRIPTS / "review_calibration_report.py"), "--json",
                           "--weeks", str(weeks), "--state-dir", str(state_dir)], capture_output=True, text=True)
    if proc.returncode != 0:
        return {}
    try:
        data = json.loads(proc.stdout)
        rows, partial = data["rows"], bool(data["unreadable_lines"] or data["undated_lines"])
        found = {}
        for row in rows:
            year, week = (int(part) for part in row["week"].split("-W"))
            month = date.fromisocalendar(year, week, 4).strftime("%Y-%m")
            cell = found.setdefault(row["seat"], {}).setdefault(month, {"contradictions": 0, "raised_to_blocking": 0})
            cell["contradictions"] += row["contradictions"]
            cell["raised_to_blocking"] += row["raised_to_blocking"]
        if partial:  # a zero counted while lines were dropped is not evidence of zero
            found = {s: {m: c for m, c in months.items() if c["contradictions"]} for s, months in found.items()}
        return found
    except (ValueError, KeyError, TypeError):
        return {}


def held_unknown(state_dir: Path) -> list:
    claims = state_dir / "review_calibration" / "claims"
    names = [p.name for p in claims.iterdir() if not p.name.startswith(".")] if claims.is_dir() else []
    return [n.split(".") for n in sorted(names) if rcr.claim_state(claims / n)[0] == "held_unknown"]


def empty_seat() -> dict:
    return {"counts": dict.fromkeys(("completed", "failed", "unknown", "refused"), 0), "items": {},
            "tokens": 0, "duration_seconds": 0.0, "digests": set(), "prompts": {}}


def add_held(out: dict, held: list) -> None:
    """Count each held claim without a run entry as unknown; a seat or month known only from claims is created."""
    for month, case, seat_name, repeat, digest in (p for p in held if len(p) == 5):
        seat = out.setdefault(month, {}).setdefault(seat_name, empty_seat())
        item = (case, int(repeat[1:]) if repeat[1:].isdigit() else None)
        if item not in seat["items"]:
            seat["counts"]["unknown"] += 1
            seat["items"][item] = "held_unknown"
            seat["digests"].add(digest)


def month_seats(runs: list, scored: list, held: list, datasets: dict, repeats: int, cal: dict) -> dict:
    """month -> seat -> figures, items, plus month-level identity."""
    out = {}
    for rec in runs:
        if rec.get("event") == "claim_released" or not isinstance(rec.get("month"), str):
            continue
        seat = out.setdefault(rec["month"], {}).setdefault(str(rec.get("seat")), empty_seat())
        kind = outcome_class(rec.get("outcome"))
        seat["counts"][kind] += 1
        item, prompt = (str(rec.get("case_id")), rec.get("repeat")), rec.get("gate_prompt_digest")
        seat["items"][item] = rec.get("outcome") or "unknown"
        seat["prompts"].setdefault(item, set()).add(prompt if isinstance(prompt, str) and prompt else "None")
        seat["tokens"] += sum(v for v in (rec.get("tokens") or {}).values() if type(v) is int)
        seat["duration_seconds"] += rec["duration_seconds"] if type(rec.get("duration_seconds")) in (int, float) else 0
        seat["digests"].add(str(rec.get("dataset_digest")))
    add_held(out, held)
    for month, seats in out.items():
        for name, seat in seats.items():
            seat.update(figures(scored, month, name))
            cases = datasets.get(next(iter(seat["digests"])), {}) if len(seat["digests"]) == 1 else {}
            seat["planned"] = len(cases) * repeats if cases else None
            seat["pending"] = sorted(f"{c} r{n}" for c in cases for n in range(1, repeats + 1)
                                     if (c, n) not in seat["items"])
            seat["calibration"] = cal.get(name, {}).get(month, UNAVAILABLE)
    return out


def figures(scored: list, month: str, seat: str) -> dict:
    mine = [r for r in scored if r["month"] == month and r["seat"] == seat]
    statuses = [f["status"] for r in mine for f in r["findings"]]
    return {"detected": sum(r.get("detected") is True for r in mine),
            "false_alarms": sum(r.get("false_alarm") is True for r in mine),
            "wrong_diagnoses": statuses.count("wrong_diagnosis"), "unadjudicated": statuses.count("unadjudicated"),
            "scorer_versions": sorted({r["scorer_version"] for r in mine})}


def done_items(seat: dict) -> set:
    return {k for k, o in seat["items"].items() if o == "completed"}


def cohort_sum(scored: list, month: str, seat: str, cohort: set, key: str) -> int:
    return sum(r.get(key) is True for r in scored if r["month"] == month and r["seat"] == seat
               and (r["case_id"], r["repeat"]) in cohort)


def same_identity(key: str, new, old) -> bool:
    """A digest is like for like only as one recorded value on each side ("None" is a missing field)."""
    if key == "scorer_versions":
        return new == old
    return new == old and len(new) == 1 and "None" not in new


def prompt_reasons(seat: dict, old: dict) -> list:
    """The prompt holds the case's diff, so its digest is compared per shared completed item."""
    both = done_items(seat) & done_items(old)
    if not both:
        return ["no_shared_completed_items"]
    pairs = [(seat["prompts"].get(k, set()), old["prompts"].get(k, set())) for k in both]
    if any(len(side - {"None"}) > 1 for pair in pairs for side in pair):
        return ["gate_prompt_digest_mixed_within_month"]
    if any(new != before or len(new) != 1 or "None" in new for new, before in pairs):
        return ["gate_prompt_digest_differs"]
    return []


def compare(prev: dict, cur: dict, scored: list, minimum: float) -> dict:
    """Per seat of ``cur``: not comparable with reasons, or deltas on the intersection of completed items."""
    out = {}
    for name, seat in cur.items():
        old, reasons = prev.get(name), []
        if old is None:
            reasons.append("seat_absent_in_previous_month")
        else:
            if not same_identity("digests", seat["digests"], old["digests"]):
                reasons.append("dataset_digest_differs")
            reasons += prompt_reasons(seat, old)
            if not same_identity("scorer_versions", seat["scorer_versions"], old["scorer_versions"]):
                reasons.append("scorer_version_differs")
            for tag, side in (("current", seat), ("previous", old)):
                done = side["counts"]["completed"]
                if side["planned"] is None:
                    reasons.append(f"{tag}_planned_unknown")
                elif done < minimum * side["planned"]:
                    reasons.append(f"{tag}_completed_{done}_of_{side['planned']}_under_{minimum:.0%}")
        if reasons:
            out[name] = {"comparable": False, "reasons": reasons}
            continue
        both = done_items(seat) & done_items(old)
        outside = sorted((f"{c} r{n}", old["items"].get((c, n), "absent"), seat["items"].get((c, n), "absent"))
                         for c, n in (set(seat["items"]) | set(old["items"])) - both)
        out[name] = {"comparable": True, "cohort": len(both), "outside": outside,
                     **{key: [cohort_sum(scored, s["_month"], name, both, key) for s in (old, seat)]
                        for key in ("detected", "false_alarm")}}
    return out


def month_state(seats: dict) -> str:
    done = all(not s["pending"] and s["planned"] is not None and s["counts"]["completed"] >= s["planned"]
               for s in seats.values())
    return "complete" if done else "incomplete"


def build_record(args, state_dir: Path) -> dict:
    runs = rcsc.read_lines(state_dir, "runs", required=True)
    root = Path(args.root if args.root is not None else SCRIPTS.parent)
    report = rcsc.build_report(state_dir, root, None)
    cal = calibration(state_dir, args.calibration_weeks)
    months = month_seats(runs, report["records"], held_unknown(state_dir), rcsc.load_datasets(root),
                         args.repeats, cal)
    for month, seats in months.items():
        for seat in seats.values():
            seat["_month"] = month
    order = sorted(months)
    comparison = {m: compare(months[order[i - 1]], months[m], report["records"], args.min_completed)
                  for i, m in enumerate(order) if i}
    clean = {m: {s: {k: (sorted(v) if isinstance(v, set) else v) for k, v in f.items()
                     if k not in ("items", "prompts", "_month")}
                 | {"items": {f"{c} r{n}": o for (c, n), o in f["items"].items()},
                    "prompts": {f"{c} r{n}": sorted(d) for (c, n), d in f["prompts"].items()}}
                 for s, f in seats.items()}
             for m, seats in months.items()}
    return {"scorer_version": rcsc.SCORER_VERSION, "min_completed": args.min_completed, "months": clean,
            "state": {m: month_state(seats) for m, seats in months.items()},
            "comparison": comparison, "unscored": report["unscored"]}


def render(record: dict, only: str | None = None) -> str:
    lines = []
    for month, seats in sorted(record["months"].items()):
        if only and month != only:
            continue
        for name, s in sorted(seats.items()):
            c, planned = s["counts"], s["planned"] if s["planned"] is not None else "unknown"
            lines.append(f"{month} {name} planned={planned} completed={c['completed']} failed={c['failed']} "
                         f"unknown={c['unknown']} refused={c['refused']} detected={s['detected']} "
                         f"wrong_diagnosis={s['wrong_diagnoses']} false_alarm={s['false_alarms']} "
                         f"unadjudicated={s['unadjudicated']} tokens: {s['tokens']} duration={s['duration_seconds']:.1f}s")
            cal = s["calibration"] if isinstance(s["calibration"], str) else (
                f"contradictions={s['calibration']['contradictions']} raised={s['calibration']['raised_to_blocking']}")
            lines.append(f"  calibration: {cal}")
        for name, cmp in sorted(record["comparison"].get(month, {}).items()):
            if not cmp["comparable"]:
                lines.append(f"  {name}: not comparable with the previous month: {', '.join(cmp['reasons'])}")
                continue
            lines.append(f"  {name}: cohort={cmp['cohort']} detected {cmp['detected'][0]}->{cmp['detected'][1]} "
                         f"false_alarm {cmp['false_alarm'][0]}->{cmp['false_alarm'][1]}")
            lines += [f"    outside cohort {item} previous={a} current={b}" for item, a, b in cmp["outside"]]
    return "\n".join(lines + [f"unscored {u['result_id']} {u['reason']}" for u in record["unscored"]])


def closed_line(month: str) -> str:
    return f"{month} is closed: its remaining items cannot be run any more"


def state_lines(args, record: dict) -> list:
    """Per month: its state, its pending items, and how to resume it while run-set can still reach it."""
    lines = []
    for month, state in sorted(record["state"].items()):
        if args.month and month != args.month:
            continue
        seats = record["months"][month]
        lines.append(f"{month} {state}")
        if state == "complete":
            continue
        pending = [f"{n}:{p}" for n, s in sorted(seats.items()) for p in s["pending"]]
        lines.append(f"  pending: {', '.join(pending) or 'none (see failed/unknown)'}")
        lines.append(f"resume:\n{resume_hint(args, sorted(seats))}" if month == rcr._month() else closed_line(month))
    return lines


def cmd_report(args, state_dir: Path) -> int:
    record = build_record(args, state_dir)
    if args.json:
        print(json.dumps(record, indent=1, allow_nan=False))
    else:
        print("\n".join([render(record, args.month), *state_lines(args, record)]))
    return 0


def deliver_point(project_id: str, question: str, block: str, queue_dir: Path | None) -> str:
    """Open and present the status point, or finish an earlier delivery that stopped between the two.

    Ask, ledger check and present run under one lock, so two deliveries cannot both present the point."""
    import operator_queue as oq
    import operator_queue_ask as qa
    import operator_queue_inbox as inbox
    sdir = inbox._sdir(project_id, queue_dir)
    sdir.mkdir(parents=True, exist_ok=True)
    with open(sdir / ".calibration_deliver.lock", "a+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        line = qa.ask(project_id, bron="vraag", ref="antwoord", vraag=question, sluit_bij="the operator has read the record",
                      kopieerblok=block, opened_by="calibration-monthly", state_dir=sdir)
        if line is not None:
            pid, said = line["point_id"], "opened"
        else:
            lines = inbox._ledger(project_id, sdir)
            ref = qa.question_ref(question)
            found = [ln["point_id"] for ln in lines
                     if ln["kind"] == "opened" and ln["bron"] == qa.BRON["vraag"] and ln["ref"] == ref]
            if not found:
                raise rcr.Refused("inbox_point_missing")
            pid, said = found[0], "re-presented"
            on_status = [ln for ln in lines if ln["kind"] == "presented" and ln["kanaal"] == "status"]
            if oq.presented_counts(on_status).get(pid):
                return "already presented"
            if any(ln["kind"] == "closed" and ln["point_id"] == pid for ln in lines):
                raise rcr.Refused("inbox_point_closed_unpresented")
        inbox.present(project_id, [pid], kanaal="status", sessie="calibration-monthly", state_dir=sdir)
        return said


def given_paths(args) -> str:
    given = "" if args.root is None else f" --root {shlex.quote(str(Path(args.root).resolve()))}"
    if args.state_dir:
        given += f" --state-dir {shlex.quote(str(Path(args.state_dir).resolve()))}"
    return given


def resume_hint(args, seats: list) -> str:
    given = given_paths(args)
    return "\n".join(f"python3 scripts/review_calibration_run.py run-set --seat {n} --repeats {args.repeats}{given}"
                     for n in seats)


def cmd_deliver(args, state_dir: Path) -> int:
    sys.path.insert(0, str(SCRIPTS / "lib"))  # scripts/daily_metrics.py must not shadow the package the queue imports
    if not MONTH.fullmatch(args.month or ""):
        raise rcr.Refused("month_invalid")
    project_id = args.project_id or rcr.vnx_paths.project_id_from_state_dir(state_dir)
    if not project_id:
        raise rcr.Refused("project_unknown")
    record = build_record(args, state_dir)
    seats = record["months"].get(args.month)
    if not seats:
        raise rcr.Refused("month_has_no_runs")
    path = state_dir / "review_calibration" / "monthly" / f"{args.month}.json"
    atomic_write_json(path, record)
    question = f"Calibration {args.month}: record {path.name}"  # the dedupe key: project and month only
    repeats = "" if args.repeats == 2 else f" --repeats {args.repeats}"
    block = (f"record: {path}\npython3 scripts/review_calibration_monthly.py report --month {args.month}"
             f"{repeats}{given_paths(args)}")
    said = deliver_point(project_id, question, block, args.inbox_state_dir and Path(args.inbox_state_dir))
    print(f"record {path}\n{said}: {question}")
    if record["state"][args.month] == "incomplete" and args.month != rcr._month():
        print(closed_line(args.month))
    return 0


def _parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--root", help="repository that holds the case set")
    common.add_argument("--state-dir", help="runs and claims (default: the project's state dir)")
    common.add_argument("--repeats", type=int, default=2, help="planned repeats per case and seat (run-set default)")
    common.add_argument("--min-completed", type=float, default=MIN_COMPLETED)
    common.add_argument("--calibration-weeks", type=int, default=8, help="window of the K2 report")
    ap = argparse.ArgumentParser(description="Monthly calibration record per seat.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    rep = sub.add_parser("report", parents=[common], help="print the record")
    rep.add_argument("--month", help="YYYY-MM")
    rep.add_argument("--json", action="store_true")
    dlv = sub.add_parser("deliver", parents=[common], help="write the record, open the status point")
    dlv.add_argument("--month", required=True)
    dlv.add_argument("--project-id", default="")
    dlv.add_argument("--inbox-state-dir", help="queue state dir (tests)")
    return ap


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.repeats < 1 or not 0 < args.min_completed <= 1 or args.calibration_weeks < 1:
            raise rcr.Refused("argument_out_of_range")
        return globals()[f"cmd_{args.cmd}"](args, rcr._state_dir(args.state_dir))
    except rcr.Refused as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # a traceback could carry paths or finding text
        print(f"ERROR: internal_error ({type(exc).__name__})", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
