#!/usr/bin/env python3
"""Score calibration findings by mechanism, with human confirmation and adjudication (ADR-103).
``score`` reads ``<state dir>/review_calibration/runs.ndjson`` and never writes it. A finding on a
fault case (groups A and B) is a ``candidate`` when file, line range and a mechanism term match; it
is ``credited`` only after ``confirm ... right``. Every finding on a clean case (group C) is
``unadjudicated`` until ``adjudicate`` labels it. A finding index counts from 0.
``confirm`` and ``adjudicate`` append to ``confirmations.ndjson`` and ``adjudications.ndjson``
next to the runs; the last line per key wins.
``compare`` holds a stack of seats against seat 2 (ADR-131, decision 8) and prints the entry for
``configs/single_vendor_bar.json``; a person writes that file, this command writes nothing.
Exit 0: done. Exit 1: refused, ``score`` left a record unscored (listed under ``unscored``), or
``compare`` has no result.
Exit 2: internal error.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
import review_calibration_run as rcr  # noqa: E402
import review_calibration_set as rcs  # noqa: E402
import single_vendor_bar  # noqa: E402  (scripts/lib is on the path through rcr)

SCORER_VERSION = 1  # raise on any change to what a status or a false alarm means
DIAGNOSES, LABELS = ("right", "wrong"), ("known_minor", "new_defect", "false_alarm")
OUTCOMES = ("completed", *rcr.CALL_ERRORS, "malformed", "empty")
# ledger -> (key fields, value field, allowed values)
DECISIONS = {"confirmations": (("case_digest", "finding_digest"), "diagnosis", DIAGNOSES),
             "adjudications": (("result_id", "finding_index"), "label", LABELS)}


class Unscorable(Exception):
    """One record that cannot be scored; the message is a reason code."""


def _ledger(state_dir: Path, name: str) -> Path:
    return state_dir / "review_calibration" / f"{name}.ndjson"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def read_lines(state_dir: Path, name: str, *, required: bool = False) -> list:
    """Every line as an object. A line that is not one refuses: it may be the one that counts."""
    try:
        raw = _ledger(state_dir, name).read_bytes()
    except FileNotFoundError:
        if required:
            raise rcr.Refused(f"{name}_missing") from None
        return []
    except OSError as exc:
        raise rcr.Refused(f"{name}_unreadable ({type(exc).__name__})") from None
    rows = []
    for number, line in enumerate(raw.split(b"\n"), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            row = None
        if not isinstance(row, dict):
            raise rcr.Refused(f"{name}_malformed (line {number})")
        rows.append(row)
    return rows


def decisions(state_dir: Path, name: str) -> dict:
    """key -> value of the last line with that key."""
    keys, field, allowed = DECISIONS[name]
    found = {}
    for row in read_lines(state_dir, name):
        key = tuple(row.get(k) for k in keys)
        if row.get(field) not in allowed or not all(type(part) in (str, int) for part in key):
            raise rcr.Refused(f"{name}_malformed (entry)")
        found[key] = row[field]
    return found


def load_datasets(root: Path) -> dict:
    """dataset digest -> {case id: case}, for every set version in the repository."""
    datasets = {}
    for path in sorted((root / rcs.SET_DIR).glob("v*/cases.json")):
        try:
            cases = rcs._load(path)
            datasets[rcs.make_lock(0, cases)["set_digest"]] = {c["id"]: c for c in cases}
        except (rcs.SetError, KeyError, TypeError, ValueError):
            print(f"WARNING: set_version_unreadable ({path.parent.name})", file=sys.stderr)
    return datasets


def case_of(record: dict, datasets: dict) -> dict:
    """The case a completed record ran on, after checking both carry what scoring reads."""
    findings = record.get("findings")
    if not isinstance(record.get("record_id"), str) or not isinstance(findings, list) or not all(
            isinstance(f, dict) and isinstance(f.get("message"), str) for f in findings):
        raise Unscorable("record_invalid")
    cases = datasets.get(str(record.get("dataset_digest")))
    if cases is None:
        raise Unscorable("dataset_unknown")
    case = cases.get(str(record.get("case_id")))
    if case is None:
        raise Unscorable("case_unknown")
    if case.get("group") != "C" and (case.get("group") not in ("A", "B") or not all(
            isinstance(case.get(k), kind) for k, kind in
            (("fault_files", list), ("fault_lines", dict), ("mechanism_terms", list)))):
        raise Unscorable("case_invalid")
    return case


def match(finding: dict, case: dict) -> str:
    """``candidate``, ``wrong_diagnosis`` (fault file, no term) or ``unmatched``."""
    path, line = finding.get("file_path"), finding.get("line")
    if path not in case["fault_files"]:
        return "unmatched"
    message = finding["message"].casefold()
    if not any(term.strip() and term.casefold() in message for term in case["mechanism_terms"]):
        return "wrong_diagnosis"
    ranges = case["fault_lines"].get(path, [])
    inside = type(line) is int and any(first <= line <= last for first, last in ranges)
    return "candidate" if inside else "unmatched"


def confirmation_key(case: dict, finding: dict) -> tuple:
    """A confirmation holds for the same finding text on the same, unchanged case."""
    return rcs.digest(case), hashlib.sha256(finding["message"].encode("utf-8")).hexdigest()


def status_of(record: dict, index: int, case: dict, confirmed: dict, labelled: dict) -> str:
    if case["group"] == "C":
        return labelled.get((record["record_id"], index), "unadjudicated")
    finding = record["findings"][index]
    status = match(finding, case)
    if status != "candidate":
        return status
    diagnosis = confirmed.get(confirmation_key(case, finding))
    return {"right": "credited", "wrong": "wrong_diagnosis"}.get(diagnosis, "candidate")


def false_alarm(verdict, statuses: list):
    """ADR-103: a ``fail`` on a clean head without a finding that holds up. None: not decided yet."""
    if verdict == "pass" or {"known_minor", "new_defect"} & set(statuses):
        return False
    if verdict != "fail" or "unadjudicated" in statuses:
        return None
    return True


def score_record(record: dict, case: dict, confirmed: dict, labelled: dict) -> dict:
    rows = [{"finding_index": i, "scorer_version": SCORER_VERSION,
             "status": status_of(record, i, case, confirmed, labelled),
             "file_path": f.get("file_path"), "line": f.get("line"), "message": f["message"]}
            for i, f in enumerate(record["findings"])]
    scored = {"result_id": record["record_id"], "scorer_version": SCORER_VERSION, "group": case["group"],
              **{k: record.get(k) for k in ("case_id", "seat", "repeat", "month", "verdict",
                                            "dataset_digest", "gate_prompt_digest")},
              "findings": rows}
    statuses = [row["status"] for row in rows]
    if case["group"] == "C":
        scored["false_alarm"] = false_alarm(record.get("verdict"), statuses)
    else:
        scored["detected"] = "credited" in statuses
        scored["fault_mechanism"] = case.get("fault_mechanism")
    return scored


def build_report(state_dir: Path, root: Path, month: str | None) -> dict:
    runs = read_lines(state_dir, "runs", required=True)
    confirmed, labelled = (decisions(state_dir, name) for name in DECISIONS)
    datasets = load_datasets(root)
    scored, unscored = [], []
    for record in runs:
        if record.get("event") == "claim_released":
            continue
        if month and isinstance(record.get("month"), str) and record["month"] != month:
            continue
        try:
            if record.get("outcome") not in OUTCOMES or not isinstance(record.get("month"), str):
                raise Unscorable("record_invalid")
            if record["outcome"] == "completed":
                scored.append(score_record(record, case_of(record, datasets), confirmed, labelled))
        except Unscorable as exc:
            unscored.append({"result_id": record.get("record_id"), "reason": str(exc)})
    drafts = [{"result_id": r["result_id"], "case_id": r["case_id"], **f}
              for r in scored for f in r["findings"] if f["status"] == "new_defect"]
    return {"scorer_version": SCORER_VERSION, "month": month, "records": scored,
            "unscored": unscored, "i3_candidates": drafts}


def render(report: dict) -> str:
    lines = []
    for record in report["records"]:
        key = "false_alarm" if record["group"] == "C" else "detected"
        lines.append(f"{record['result_id']} {record['case_id']} {record['seat']} r{record['repeat']} "
                     f"{key}={json.dumps(record[key])} scorer={record['scorer_version']}")
        for f in record["findings"]:
            lines.append(f"  {record['result_id']} {f['finding_index']} {f['status']} "
                         f"{json.dumps(f['file_path'])}:{json.dumps(f['line'])} {json.dumps(f['message'])}")
            if f["status"] == "candidate":
                lines.append(f"    known fault: {json.dumps(record['fault_mechanism'])}")
    lines += [f"i3_candidate {c['result_id']} {c['finding_index']} {c['case_id']}" for c in report["i3_candidates"]]
    lines += [f"unscored {u['result_id']} {u['reason']}" for u in report["unscored"]]
    total = f"scored={len(report['records'])} unscored={len(report['unscored'])} scorer={report['scorer_version']}"
    return "\n".join([*lines, total])


def cmd_score(args, state_dir: Path) -> int:
    if args.month and not re.fullmatch(r"\d{4}-\d{2}", args.month):
        raise rcr.Refused("month_invalid")
    report = build_report(state_dir, Path(args.root), args.month)
    print(json.dumps(report, indent=1, allow_nan=False) if args.json else render(report))
    return 1 if report["unscored"] else 0


def find_finding(args, state_dir: Path) -> tuple:
    """(record, case) of exactly this result id, with ``args.index`` inside its findings."""
    matches = [r for r in read_lines(state_dir, "runs", required=True)
               if r.get("record_id") == args.result_id]
    if len(matches) != 1:
        raise rcr.Refused("unknown_result" if not matches else "result_not_unique")
    if (record := matches[0]).get("outcome") != "completed":
        raise rcr.Refused("result_not_completed")
    try:
        case = case_of(record, load_datasets(Path(args.root)))
    except Unscorable as exc:
        raise rcr.Refused(str(exc)) from None
    if not 0 <= args.index < len(record["findings"]):
        raise rcr.Refused("finding_index_out_of_range")
    return record, case


def cmd_confirm(args, state_dir: Path) -> int:
    record, case = find_finding(args, state_dir)
    finding = record["findings"][args.index]
    if case["group"] == "C" or match(finding, case) != "candidate":
        raise rcr.Refused("not_a_candidate")
    case_digest, finding_digest = confirmation_key(case, finding)
    rcr.append_record(_ledger(state_dir, "confirmations"), {
        "case_digest": case_digest, "finding_digest": finding_digest, "diagnosis": args.diagnosis,
        "result_id": args.result_id, "finding_index": args.index, "recorded_at": _now()})
    print(f"confirmed {args.result_id} {args.index} {args.diagnosis}")
    return 0


def cmd_adjudicate(args, state_dir: Path) -> int:
    _, case = find_finding(args, state_dir)
    if case["group"] != "C":
        raise rcr.Refused("not_a_group_c_case")
    rcr.append_record(_ledger(state_dir, "adjudications"), {
        "result_id": args.result_id, "finding_index": args.index, "label": args.label, "recorded_at": _now()})
    print(f"adjudicated {args.result_id} {args.index} {args.label}")
    return 0


def cmd_compare(args, state_dir: Path) -> int:
    if not re.fullmatch(r"\d{4}-\d{2}", args.month):
        raise rcr.Refused("month_invalid")
    found = single_vendor_bar.compare(state_dir, Path(args.root), args.month,
                                      stack=[seat.strip() for seat in args.stack.split(",")], seat2=args.seat2)
    print(" ".join(f"{key}={getattr(found, key)}" for key in (
        "result", "reason", "total", "cases", "stack_caught", "seat2_caught", "open_findings")))
    if found.result == single_vendor_bar.NO_RESULT:
        return 1
    print(json.dumps(single_vendor_bar.proposed_entry(found), indent=1, allow_nan=False))
    return 0


def _parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--root", default=str(SCRIPTS.parent), help="repository that holds the case set")
    common.add_argument("--state-dir", help="records and decisions (default: the project's state dir)")
    ap = argparse.ArgumentParser(description="Score calibration runs and record human decisions.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    score = sub.add_parser("score", parents=[common], help="status per finding of the completed runs")
    score.add_argument("--month", help="YYYY-MM")
    score.add_argument("--json", action="store_true")
    compare = sub.add_parser("compare", parents=[common], help="a stack of one vendor against seat 2")
    compare.add_argument("--month", required=True, help="YYYY-MM")
    compare.add_argument("--stack", required=True, metavar="SEAT,SEAT", help="the seats of the one vendor")
    compare.add_argument("--seat2", required=True, metavar="SEAT")
    for name, field, values, text in (
            ("confirm", "diagnosis", DIAGNOSES, "is a candidate's diagnosis right"),
            ("adjudicate", "label", LABELS, "label a finding on a clean case")):
        one = sub.add_parser(name, parents=[common], help=text)
        one.add_argument("result_id")
        one.add_argument("index", type=int, help="finding index, from 0")
        one.add_argument(field, choices=values)
    return ap


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    try:
        return globals()[f"cmd_{args.cmd}"](args, rcr._state_dir(args.state_dir))
    except rcr.Refused as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # a traceback could carry paths or finding text
        print(f"ERROR: internal_error ({type(exc).__name__})", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
