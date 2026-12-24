"""Replay merged pull requests in two versions of the code and name every looser verdict (AB-R2, part 1).

Compares risk class, seats and size verdict. That judges no refusal, so without ``--refusals`` the result is no proof for
the merge door: that flag adds the saved refusals and the constructed cases for each preflight gate (part 2,
``merge_replay_door.py``). Exit 0: every case is equal or stricter. 1: a looser, changed, not proven or not replayable
case, or an unreadable ledger line (it may hide a merge). 2: no ledger, no case, an unknown commit, a bad sum, or a
``--loosen`` control that made nothing looser.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))

import config_registry
import merge_replay_door
import pr_size_policy
from atomic_io import atomic_write_text
from config_store_db import make_db_resolver
from merge_replay_inputs import _need
from project_root import resolve_project_root
from vnx_paths import project_id_from_state_dir, resolve_paths

VERDICTS, SHA = ("equal", "stricter", "looser", "not_replayable"), re.compile(r"[0-9a-f]{40}")
CLASSES, OUTCOMES = ("low", "medium", "high", "critical"), ("GO", "WARN", "NO-GO")
LOOSEN = {  # rule: (file under scripts/lib, its text, the looser text)
    "class": ("review_risk_class.py", "return HIGH, _deciding_text(", "return MEDIUM, _deciding_text("),
    "seats": ("review_seat_evaluation.py", "stack if fail_closed or signals else stack[:1]", "stack[:1]"),
    "size": ("pr_size_policy.py", "return int(v) if", "return 1000 * int(v) if"), **merge_replay_door.LOOSEN}


def _git(root: Path, *args: str, stdin: str = "") -> bytes:
    return subprocess.run(["git", *args], cwd=root, input=stdin.encode(), stdout=subprocess.PIPE, timeout=120, check=True).stdout


def _child() -> None:
    """Runs in a child process from this source text alone, and imports the version in its working folder."""
    import json, os, sys  # noqa: E401
    answer_to, sys.stdout = sys.stdout, sys.stderr  # a print in the judged code is no answer
    told, tree, answers = json.load(sys.stdin), os.path.realpath("."), []
    sys.path[:0] = [os.path.join(tree, "scripts"), os.path.join(tree, "scripts", "lib")]

    def judge(files, stack, head_sha, lines, **_):
        import pr_size_policy, review_risk_class as risk, review_seat_evaluation as seat  # noqa: E401
        found = risk.derive_risk_class(risk.DiffReading(files=tuple(files)), head_sha=head_sha)
        signals = seat.seats_for_signals(seat.SeatSignalInput(
            stack=tuple(stack), seat1_outcome="pass", seat1_reviewer=stack[0], seat1_takeover_from="", real_warning_count=0,
            prescan_count=0, risk_class=found.risk_class, risk_paths=found.deciding, irreversible=False, head_sha=head_sha,
            path_signal=seat.UNKNOWN if any(map(risk.path_is_unnormalisable, files)) else ""))
        size = pr_size_policy.verdict(
            0, head_sha, "main", tree, project_id="replay", resolver=lambda _project, key: told["settings"].get(key),
            measurer=lambda *_: pr_size_policy.Measurement(lines, tuple(files), "", ""), grant_reader=lambda *_: ("none", None, ""))
        return {"class": found.risk_class, "seats_for_signals": signals.seats, "seats_for_risk": seat.seats_for_risk(stack, found),
                "size": size.outcome, "limit": size.limit, "limit_kind": size.limit_kind, "size_reason": size.reason}

    for case in told["cases"]:
        try:
            answers.append(judge(**case))
        except Exception as exc:  # the parent books it as not replayable, with this text
            answers.append({"error": f"{type(exc).__name__}: {exc}"})
    answer_to.write(json.dumps(answers))


def _answers(root: Path, commit: str, folder: Path, loosen: str | None, told: dict[str, Any]) -> list[dict[str, Any]]:
    """The answers of one version, from its own copy. A child without a full answer makes every case not replayable."""
    with tarfile.open(fileobj=io.BytesIO(_git(root, "archive", "--format=tar", commit, "scripts"))) as archive:
        archive.extractall(folder, filter="data")
    if loosen:
        name, text, looser = LOOSEN[loosen]
        source = (folder / "scripts" / "lib" / name).read_text(encoding="utf-8")
        _need(source.count(text) == 1, f"--loosen {loosen}: {name} does not hold this text exactly once: {text}")
        atomic_write_text(folder / "scripts" / "lib" / name, source.replace(text, looser))
    env = {**{k: v for k, v in os.environ.items() if k[:4] != "VNX_"}, "HOME": str(folder)}  # no setting but the given ones
    try:
        answers = merge_replay_door.run_child(_child, folder, env, told)
        _need(len(answers) == len(told["cases"]), "the child process did not answer every case")
        return answers
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return [{"error": f"{type(exc).__name__}: {exc}"}] * len(told["cases"])


def _receipts(state: Path, since: float, until: float) -> tuple[list[dict[str, Any]], list[str]]:
    """``(merges in the window, unreadable lines)``; a merge without a readable time is an unreadable line."""
    merges, unreadable = [], []
    for number, raw in enumerate((state / "t0_receipts.ndjson").read_bytes().splitlines(), 1):
        try:
            line = json.loads(raw) if raw.strip() else {}
            _need(isinstance(line, dict), "the line is no object")
            if line.get("event_type") == "pr_merged":
                when = datetime.fromisoformat(str(line.get("timestamp")).replace("Z", "+00:00"))
                _need(when.tzinfo, "the timestamp has no time zone")
                merges += [line] if since <= when.timestamp() < until else []
        except ValueError as exc:
            unreadable.append(f"line {number}: {exc}")
    return merges, unreadable


def _diffs(root: Path, shas: list[str]) -> dict[str, dict[str, Any]]:
    """Files and lines of each commit against its first parent; a commit or parent that git lacks is left out."""
    found = _git(root, "cat-file", "--batch-check", stdin="".join(f"{s}^{{commit}}\n{s}^1\n" for s in shas)).decode().splitlines()
    pairs = [(sha, parent.split()[0]) for sha, own, parent in zip(shas, found[::2], found[1::2])
             if own.split()[1] == parent.split()[1] == "commit"]
    diffs: dict[str, dict[str, Any]] = {sha: {"files": [], "lines": 0} for sha, _ in pairs}
    numstat = _git(root, "diff-tree", "--stdin", "-r", "-z", "--no-renames", "--numstat", stdin="".join(f"{s} {p}\n" for s, p in pairs))
    for entry in filter(None, numstat.decode("utf-8", "surrogateescape").split("\0")):
        added, *rest = entry.split("\t", 2)
        if not rest:  # the commit that the next entries belong to
            diff = diffs[added]
            continue
        diff["files"].append(rest[1])
        diff["lines"] += 0 if added == rest[0] == "-" else int(added) + int(rest[0])  # "-": a binary file
    return diffs


def _case(receipt: dict[str, Any], diffs: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """One row of the report. It is not replayable until both versions have answered; ``reason`` names a missing input."""
    sha, seats = str(receipt.get("merge_sha")), receipt.get("review_seats")
    stack, head = (seats.get(name) if isinstance(seats, dict) else None for name in ("stack", "head_sha"))
    reason = ("the receipt has no full merge_sha" if not SHA.fullmatch(sha)
              else "the merge commit or its first parent is not in git" if sha not in diffs
              else "the merge commit changes no file" if not diffs[sha]["files"]
              else "the receipt has no review stack" if not (isinstance(stack, list) and stack and all(isinstance(s, str) and s.strip() for s in stack))
              else "the receipt has no full reviewed head" if not SHA.fullmatch(str(head))  # the signal rule then keeps every seat and hides a change
              else "")
    return {"pr": receipt.get("pr_number"), "merge_sha": sha, "verdict": "not_replayable", "looser": [], "stricter": [], "reason": reason,
            "stack": stack, "head_sha": head, **diffs.get(sha, {})}


def _compare(old: dict[str, Any], new: dict[str, Any]) -> tuple[list[str], list[str]]:
    """``(looser, stricter)``: every difference by name. A GO without a limit (mode off) counts as the highest limit."""
    for version, answer in (("baseline", old), ("candidate", new)):
        _need("error" not in answer, f"{version}: {answer.get('error')}")
        _need(answer["seats_for_signals"] and answer["seats_for_risk"], f"{version}: a seat rule gave no seat")
        _need(answer["limit"] is not None or answer["size"] == "GO", f"{version}: a size verdict without a limit: {answer['size_reason']}")
    looser, stricter = [], []
    for name, key, rank in (("class", "class", CLASSES.index), ("size verdict", "size", OUTCOMES.index),
                            ("size limit", "limit", lambda v: float("-inf") if v is None else -v),
                            ("size limit kind", "limit_kind", lambda v: v == "security")):
        if rank(old[key]) != rank(new[key]):
            (looser if rank(new[key]) < rank(old[key]) else stricter).append(f"{name}: {old[key]} -> {new[key]}")
    for key in ("seats_for_signals", "seats_for_risk"):
        looser += [f"seats: {key} lost {seat}" for seat in old[key] if seat not in new[key]]
        stricter += [f"seats: {key} gained {seat}" for seat in new[key] if seat not in old[key]]
    return looser, stricter


def replay(root: Path, state: Path, args: argparse.Namespace) -> dict[str, Any]:
    (date, base), (_, candidate) = (_git(root, "rev-list", "--max-count=1", "--timestamp", "--end-of-options", f"{name}^{{commit}}")
                                    .decode().split() for name in (args.baseline, args.candidate))
    receipts, unreadable = _receipts(state, int(date) - args.days * 86400, int(date))
    _need(receipts, f"no pr_merged receipt in the {args.days} days before the baseline")
    resolver, project = make_db_resolver(lambda _project: state, raise_on_error=True), project_id_from_state_dir(state)
    settings = {key: config_registry.resolve_with_source(key, project, resolver, strict_resolver=True) for key in pr_size_policy.KEYS}
    _need(not any(source in config_registry.ERROR_SOURCES for _, source in settings.values()), f"the settings are unreadable: {settings}")
    diffs = _diffs(root, sorted(filter(SHA.fullmatch, {str(r.get("merge_sha")) for r in receipts})))
    rows = [_case(receipt, diffs) for receipt in receipts]
    asked = [row for row in rows if not row["reason"]]
    # A default is a rule of the code, so each version uses its own: a raised default limit is then seen.
    told = {"settings": {k: v for k, (v, source) in settings.items() if source != "default"}, "cases": asked}
    with tempfile.TemporaryDirectory(prefix="merge-replay-") as tmp, ThreadPoolExecutor(2) as pool:
        both = ((base, Path(tmp) / "baseline", None), (candidate, Path(tmp) / "candidate", args.loosen))
        answers = list(pool.map(lambda version: _answers(root, *version, told), both))
        door = merge_replay_door.replay_door(both[0][1], both[1][1], Path(tmp), args.refusals) if args.refusals else {}
    for row, old, new in zip(asked, *answers):
        row.update(baseline=old, candidate=new)
        try:
            row["looser"], row["stricter"] = _compare(old, new)
            row["verdict"] = "looser" if row["looser"] else "stricter" if row["stricter"] else "equal"
        except ValueError as exc:
            row["reason"] = str(exc)
    _need(not args.loosen or any(text.startswith(args.loosen) for row in rows for text in row["looser"])
          or any((row["gate"], row["verdict"]) == (args.loosen, "looser") for row in door.get("cases", ())),
          f"--loosen {args.loosen}: no case became looser, so this run proves nothing")
    return {"baseline": base, "candidate": candidate, "days": args.days, "loosened": args.loosen, "settings": settings, "read": len(receipts),
            **{v: sum(row["verdict"] == v for row in rows) for v in VERDICTS}, "unreadable_lines": unreadable, "cases": rows,
            **({"door": door} if door else {})}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--baseline", required=True, help="commit of the old version; its date ends the window")
    parser.add_argument("--candidate", default="HEAD", help="commit of the new version (default: HEAD)")
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--loosen", choices=sorted(LOOSEN), help="control run: loosen one rule of the candidate; must report looser")
    parser.add_argument("--refusals", type=Path, help="folder with the saved inputs of merge_replay_inputs.py: also replay the merge door")
    parser.add_argument("--out", type=Path, help="also write the JSON report to this file")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        state = Path(resolve_paths()["VNX_STATE_DIR"]).resolve()
        _need(not args.out or state not in args.out.resolve().parents, "--out lies inside the state folder, which this tool only reads")
        report = replay(resolve_project_root(__file__), state, args)
        _need(sum(report[v] for v in VERDICTS) == report["read"], f"the four numbers do not add up to the {report['read']} receipts read")
        if args.out:
            atomic_write_text(args.out.resolve(), json.dumps(report, indent=2))
    except (OSError, ValueError, RuntimeError, tarfile.TarError, subprocess.SubprocessError) as exc:
        print(f"merge_replay: {exc}", file=sys.stderr)
        return 2
    door, open_door = report.get("door", {}), merge_replay_door.open_rows(report["door"]) if args.refusals else []
    rows = [f"{r['verdict']}: #{r['pr']} {r['looser']} {r['stricter']} {r['reason']}" for r in report["cases"] if r["verdict"] != "equal"]
    print(json.dumps(report, indent=2) if args.json else "\n".join(rows + open_door + [
        f"{r['how']}: {r['key']} #{r['pr']} {r['gate']} {r['cause']} {r['case']} {r['verdict']}" for r in door.get("refusals", ())] + [
        f"{k}: {v}" for part in (report, door) for k, v in part.items() if k not in ("cases", "door", "refusals")]))
    return 1 if report["looser"] or report["not_replayable"] or report["unreadable_lines"] or open_door else 0


if __name__ == "__main__":
    sys.exit(main())
