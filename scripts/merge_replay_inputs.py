"""List every refused merge, class it, and save once what the refusing gate read (AB-R1).

Writes only in ``--out``. Exit 0: every refusal that needs a replay has its input. 1: an input is
missing, or a ledger line is unreadable (it may hide a refusal). 2: no ledger to read, or a bad sum.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))

from atomic_io import atomic_write_text
from forge_protection_drift import _MERGE_QUEUE_QUERY
from gate_obligations import iter_obligations, obligation_matches_pr
from vnx_paths import resolve_paths

SCHEMA, RUN_LIMIT = "merge-replay-input/1", 100
RUN_TEXTS = ("conclusion", "headSha", "status", "createdAt", "updatedAt", "workflowName")
INPUTS = ("saved", "input_missing", "unreadable", "not_needed")


def _need(ok: Any, reason: str) -> None:
    if not ok:
        raise ValueError(reason)


def run_gh(args: List[str], cwd: Path) -> str:
    """The one place that calls ``gh``; whatever goes wrong raises, and :func:`_save` turns it into a missing input."""
    proc = subprocess.run(["gh", *args], cwd=str(cwd), capture_output=True, text=True, timeout=30)
    _need(proc.returncode == 0, f"gh exit {proc.returncode}: {proc.stderr.strip()[:200]}")
    return proc.stdout


def _ci_input(refusal: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    head, fields = refusal["head_sha"], ",".join(("databaseId", *RUN_TEXTS))
    runs = json.loads(run_gh(["run", "list", "--commit", head, "--limit", str(RUN_LIMIT), "--json", fields], ctx["root"]))
    return {"runs": runs, "note": "every workflow of the head, as it is today; the gate reads one workflow"}


def _check_ci(held: Dict[str, Any], refusal: Dict[str, Any], ctx: Dict[str, Any]) -> None:
    runs = held["runs"]
    _need(isinstance(runs, list) and 0 < len(runs) < RUN_LIMIT, "no list of check runs, or one that may be cut off")
    _need(all(type(run["databaseId"]) is int and all(isinstance(run[k], str) for k in RUN_TEXTS) and run["status"]
              and run["headSha"] == refusal["head_sha"] for run in runs), "a check run is incomplete or of another head")


def _records(folder: Path, pr: int) -> Dict[str, Any]:
    """Every record of this pull request; an unreadable file is an error when its name is of this one."""
    found = {}
    for path in sorted(p for p in folder.iterdir() if p.suffix == ".json") if folder.exists() else ():  # glob hides a denied folder
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            _need(not re.match(rf"(pr-?)?{pr}-", path.name), f"{path.name} is unreadable: {exc}")
            continue
        if isinstance(record, dict) and str(pr) in (str(record.get("pr_id")), str(record.get("pr_number"))):
            found[path.name] = record
    return found


def _review_input(refusal: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    head, pr, gates = refusal["head_sha"], refusal.get("pr_number"), ctx["state"] / "review_gates"
    _need(type(pr) is int, "the refusal names no pull request")
    results, requests = _records(gates / "results", pr), _records(gates / "requests", pr)
    ledger = gates / "rounds.ndjson"  # read raw: its own reader makes a lock file in the state folder
    lines = ledger.read_text(encoding="utf-8").splitlines() if ledger.exists() else []
    return {"results": results, "requests": requests,
            "obligations": [r for _, r in iter_obligations(ctx["state"]) if obligation_matches_pr(r, pr)],
            "rounds": [r for r in map(json.loads, filter(str.strip, lines)) if r["pr_number"] == pr],
            "reports": {p: Path(p).read_text(encoding="utf-8") for r in results.values()
                        if r.get("commit_sha") == head and (p := r.get("report_path"))},
            "note": "the records as they are today; one may be newer than the refusal"}


def _check_review(held: Dict[str, Any], refusal: Dict[str, Any], ctx: Dict[str, Any]) -> None:
    on_head = [r for r in held["results"].values() if r.get("commit_sha") == refusal["head_sha"]]
    _need(on_head, "no gate record of this head")
    kinds = {"requests": dict, "obligations": list, "rounds": list, "reports": dict}
    _need(all(isinstance(held[name], kind) for name, kind in kinds.items()), "the requests, obligations, rounds or reports are not there")
    _need(all(isinstance(held["reports"][r["report_path"]], str) for r in on_head if r.get("report_path")), "a report has no text")


def _contract_input(refusal: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    """Decoded and split as in ``contract_invalid_ledger``. It skips a line that is no object; one that names the dispatch is saved."""
    dispatch, before = str(refusal.get("dispatch_id") or "").strip(), ctx["before"]
    _need(dispatch, "the refusal names no dispatch")
    kept, looked_at = [], [line for line in before.decode("utf-8", "ignore").splitlines() if line.strip()]
    for line in looked_at:
        try:
            record = json.loads(line)
        except ValueError:
            record = None
        if (str(record.get("dispatch_id") or "").strip() == dispatch) if isinstance(record, dict) else (dispatch in line):
            kept.append(line)
    return {"dispatch_id": dispatch, "lines": kept, "lines_looked_at": len(looked_at), "bytes": len(before),
            "sha256": hashlib.sha256(before).hexdigest(), "note": "length and hash are of the whole ledger before the refusal"}


def _check_contract(held: Dict[str, Any], refusal: Dict[str, Any], ctx: Dict[str, Any]) -> None:
    if held["bytes"] > len(ctx["before"]):
        raise RuntimeError("the ledger was rotated after this file was saved: a new fetch would lose lines, so the file stays")
    _need(held == _contract_input(refusal, ctx), "not the lines, length and hash of this ledger part")  # an empty list may be a stripped one


def _protection_input(refusal: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    repo = "repos/{owner}/{repo}"
    queue = ["graphql", "-F", "owner={owner}", "-F", "name={repo}", "-f", "branch=main", "-f", f"query={_MERGE_QUEUE_QUERY}"]
    calls = {"protection": [f"{repo}/branches/main/protection"], "repo": [repo], "rulesets": [f"{repo}/rulesets"], "merge_queue": queue}
    live = {name: json.loads(run_gh(["api", *args], ctx["root"])) for name, args in calls.items()}
    return {"live": live, "note": "the live protection of today, not that of the refusal"}


def _check_protection(held: Dict[str, Any], refusal: Dict[str, Any], ctx: Dict[str, Any]) -> None:
    live = held["live"]
    _need(isinstance(live["protection"]["enforce_admins"]["enabled"], bool) and isinstance(live["rulesets"], list)
          and isinstance(live["repo"]["allow_auto_merge"], bool) and not live["merge_queue"].get("errors")
          and "mergeQueue" in live["merge_queue"]["data"]["repository"], "the live protection is incomplete")


FETCH = {"ci": _ci_input, "review": _review_input, "contract_invalid": _contract_input, "branch_protection": _protection_input}
CHECK = {"ci": _check_ci, "review": _check_review, "contract_invalid": _check_contract, "branch_protection": _check_protection}


def classify(refusal: Dict[str, Any]) -> Tuple[str, str]:
    """``(gate, class)``. Only an exactly empty head is a failed look-up; any other bad head stays a replay."""
    gate = str(refusal.get("refused_by") or "no_gate")
    passed = gate in ("merge", "door") or (gate == "ci" and refusal.get("head_sha") == "")
    return gate, "passed_the_gates" if passed else "needs_replay" if gate in ("no_gate", *FETCH) else "unknown_gate"


def _is_good(path: Path, key: str, gate: str, refusal: Dict[str, Any], ctx: Dict[str, Any]) -> bool:
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        CHECK[gate](saved["input"], refusal, ctx)
        return (saved["schema"], saved["refusal"], saved["receipt"]) == (SCHEMA, key, refusal) and bool(saved["input"]["note"])
    except (OSError, ValueError, LookupError, TypeError, AttributeError):  # not good means: fetch it again
        return False


def _save(gate: str, refusal: Dict[str, Any], key: str, ctx: Dict[str, Any]) -> Dict[str, str]:
    path = ctx["out"] / f"{gate}-{key}.json"
    try:
        _need(gate in FETCH, "a person must read this refusal: its gate is absent or not known here")
        _need(re.fullmatch(r"[0-9a-f]{40}", refusal.get("head_sha") or ""), "the refusal names no full head")
        if not _is_good(path, key, gate, refusal, ctx) or ctx["refresh"]:
            saved = {"schema": SCHEMA, "refusal": key, "receipt": refusal, "input": FETCH[gate](refusal, ctx)}
            CHECK[gate](saved["input"], refusal, ctx)
            atomic_write_text(path, json.dumps(saved, allow_nan=False))
        return {"input": "saved", "detail": path.name}
    except (OSError, ValueError, LookupError, TypeError, AttributeError, RuntimeError, subprocess.SubprocessError) as exc:
        return {"input": "input_missing", "detail": f"{type(exc).__name__}: {exc}"}


def collect(state: Path, root: Path, out: Path, refresh: bool = False) -> Dict[str, Any]:
    data, end, entries = (state / "t0_receipts.ndjson").read_bytes(), 0, []
    _need(data.strip(), "the receipt ledger is empty")
    for number, raw in enumerate(data.splitlines(keepends=True), 1):
        start, end = end, end + len(raw)
        try:
            line = json.loads(raw) if raw.strip() else {}
            _need(isinstance(line, dict), "the line is no object")
        except ValueError as exc:
            line, gate, kind, found = {}, "unreadable", "unreadable", {"input": "unreadable", "detail": str(exc)}
        else:
            if line.get("event_type") != "pr_merge_refused":
                continue
            (gate, kind), found = classify(line), {"input": "not_needed", "detail": ""}
        if kind in ("needs_replay", "unknown_gate"):
            ctx = {"before": data[:start], "state": state, "root": root, "out": out, "refresh": refresh}
            found = _save(gate, line, hashlib.sha256(raw.strip()).hexdigest()[:16], ctx)
        entries.append({"line": number, "pr": line.get("pr_number"), "gate": gate, "class": kind, **found})
    classes, gates, inputs = (Counter(entry[key] for entry in entries) for key in ("class", "gate", "input"))
    return {"read": len(entries), "classes": dict(classes), "gates": dict(gates), **{k: inputs[k] for k in INPUTS}, "refusals": entries}


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", required=True, type=Path, help="folder for the saved inputs")
    parser.add_argument("--state-dir", type=Path, help="state folder to read (default: that of the project)")
    parser.add_argument("--refresh", action="store_true", help="fetch a good saved input again")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        paths, out = resolve_paths(), args.out.resolve()
        state = (args.state_dir or Path(paths["VNX_STATE_DIR"])).resolve()
        _need(state not in (out, *out.parents), "--out lies inside the state folder, which this tool only reads")
        report = collect(state, Path(paths["PROJECT_ROOT"]), out, args.refresh)
        sums = [sum(report["classes"].values()), sum(report["gates"].values()), sum(report[k] for k in INPUTS)]
        _need(set(sums) == {report["read"]}, f"the counts {sums} do not add up to the {report['read']} refusals read")
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"merge_replay_inputs: {exc}", file=sys.stderr)
        return 2
    rows = ["".join(str(value or "-").ljust(width) for value, width in zip(entry.values(), (8, 8, 19, 18, 15, 0)))
            for entry in report["refusals"]] + [f"{key}: {value}" for key, value in report.items() if key != "refusals"]
    print(json.dumps(report, indent=2) if args.json else "\n".join(rows))
    return 1 if report["input_missing"] or report["unreadable"] else 0


if __name__ == "__main__":
    sys.exit(main())
