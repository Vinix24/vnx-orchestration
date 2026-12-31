#!/usr/bin/env python3
"""End-to-end proof of a sandboxed round-2 build (bouwer-sandbox S9f, ADR-100 A2, A5, A6).

``evidence --dispatch <delivery>-rK`` reads a finished round and spends nothing.
``refuse --case fetch|inputs`` fires one probe dispatch that the lane must refuse before the spawn.

One JSON line per check: ``{"check", "verdict", "evidence"}``. Exit 0 only when every check is
``pass``, 1 when any is ``fail``, 2 when none failed but one is ``unmeasured``.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
from functools import partial
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

import gh_start
import lane_inputs
import publication_record
from dispatch_bridge import stage_spec_bundle
from dispatch_start import StartRefused, _lifecycle_lines
from dispatch_worktree_isolation import _dispatch_worktree_dir as worktree_of
from dispatch_worktree_isolation import remove_dispatch_worktree_if_present
from governance_receipts import base_delivery_id
from harness_run_cost import SPAWN_REFUSED_SOURCE
from lane_publication import _git, pre_push_state
from ndjson_io import NdjsonCorruptionError, read_ndjson_strict
from project_root import resolve_project_root
from provider_costs import caller_costs_path
from vnx_paths import resolve_data_root

PASS, FAIL, UNMEASURED = "pass", "fail", "unmeasured"
REASONS = {"fetch": "base_fetch_failed", "inputs": "inputs_unavailable"}
TOKEN_FIELDS = ("input_uncached", "cache_hit", "cache_write_5m", "cache_write_1h", "output")
DOOR_TIMEOUT_S = 900
PROBE_INSTRUCTION = "Probe of a pre-spawn refusal. Change nothing and stop.\n"
# The literals dispatch_envelope._append_pre_push_report writes; it exports no constant for them.
LANE_HEADING, LANE_PREFIX = "## Pre-push check (lane)", "pre_push: "
LANE_RED_STATES = ("red", "not_run", "stale", "dirty", "no_command")


def _emit(results: list, check: str, verdict: str, evidence: str) -> None:
    results.append(verdict)
    print(json.dumps({"check": check, "verdict": verdict, "evidence": evidence}), flush=True)


def exit_code(results: list) -> int:
    if FAIL in results:
        return 1
    return 0 if results and all(v == PASS for v in results) else 2


def _run(argv: list, cwd: Path, timeout: int = 120, limit: "int | None" = 400) -> "tuple[int | None, str]":
    """``(returncode, stdout)``; ``(None, why)`` when the command did not run to its end.

    A non-zero exit gives stderr, cut at ``limit`` characters (``None``: all of it).
    """
    try:
        start = partial(gh_start.run, runner=subprocess.run) if argv[0] == "gh" else subprocess.run
        proc = start(argv, cwd=str(cwd), capture_output=True, text=True, errors="replace", timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"{type(exc).__name__}: {exc}"
    return proc.returncode, proc.stdout if proc.returncode == 0 else proc.stderr.strip()[:limit]


def _remote_head(root: Path, branch: str) -> "tuple[str | None, str]":
    """``(sha or "", detail)`` of the exact branch on origin; ``(None, why)`` when unreadable."""
    ref = f"refs/heads/{branch}"
    code, out = _run(["git", "ls-remote", "origin", ref], root)
    if code != 0:
        return None, f"ls-remote exit {code}: {out}"
    sha = next((line.split("\t")[0] for line in out.splitlines() if line.split("\t")[-1] == ref), "")
    return sha, f"origin {ref} = {sha or 'absent'}"


# --- evidence ---------------------------------------------------------------

def _base_head(state: Path, pid: str, dispatch: str) -> "tuple[str | None, str]":
    """The base sha of the start line of the highest attempt of exactly this dispatch."""
    try:
        starts, _ = _lifecycle_lines(state, pid, dispatch)
    except StartRefused as exc:
        return None, f"ledger: {exc}"
    if not starts:
        return None, "no dispatch_started line"
    sha = max(starts, key=lambda line: line["attempt"]).get("base_sha")
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40,64}", sha):
        return None, f"start line base_sha is no commit sha: {sha!r}"
    return sha, f"base head {sha}"


def _gate_branches(state: Path, delivery: str, head: str) -> "set[str]":
    """The branches of this delivery with a gate result on ``head``; a broken record naming it raises."""
    branches = set()
    for path in sorted((state / "review_gates" / "results").glob("pr-*.json")):
        text = path.read_text(encoding="utf-8")
        if head not in text:
            continue
        record = json.loads(text)
        branch = record.get("branch")
        if record.get("commit_sha") == head and base_delivery_id(branch) == f"dispatch/{delivery}":
            branches.add(branch)
    return branches


def _expected_inputs(data: Path, delivery: str, this_round: int, branches: set, head: str) -> "set[str]":
    pattern = re.compile(re.escape(delivery) + r"-r([1-9][0-9]*)\.md")
    names = {path.name for path in (data / "unified_reports").iterdir()}
    expected = {f"{delivery}.md"}
    expected |= {n for n in names if (m := pattern.fullmatch(n)) and int(m.group(1)) < this_round}
    for branch in branches:
        expected |= set(lane_inputs._gate_reports(data, data / "state", branch, head))
    return expected


def _check_inputs(wt: Path, data: Path, delivery: str, this_round: int,
                  head: "str | None", why: str) -> "tuple[str, str]":
    if not wt.is_dir():
        return UNMEASURED, f"worktree absent: {wt}"
    directory = wt / ".vnx" / "inputs"
    try:
        if directory.is_symlink() or not directory.is_dir():
            return FAIL, f"no real directory {directory}"
        modes = {p.name: p.lstat().st_mode for p in directory.iterdir()}
        bad = sorted(n for n, m in modes.items() if not stat.S_ISREG(m) or stat.S_IMODE(m) != 0o444)
        if bad:
            return FAIL, f"not a 0444 regular file: {bad}"
        if ".gitignore" not in modes or (directory / ".gitignore").read_text(encoding="utf-8").strip() != "*":
            return FAIL, ".gitignore is missing or is not '*'"
        branches = _gate_branches(data / "state", delivery, head) if head else set()
        expected = _expected_inputs(data, delivery, this_round, branches, head)
    except (OSError, ValueError, AttributeError, lane_inputs.LaneInputsRefused) as exc:
        return UNMEASURED, f"unreadable evidence: {type(exc).__name__}: {exc}"
    if missing := sorted(expected - set(modes)):
        return FAIL, f"missing inputs: {missing}"
    if not branches:
        return UNMEASURED, f"no gate result proven for the base head ({why})"
    return PASS, f"holds {sorted(expected)}"


def _check_not_published(root: Path, sha: str) -> "tuple[str, str]":
    proc = _git("ls-tree", "-r", "--name-only", sha, "--", ".vnx/inputs", cwd=root)
    if proc.returncode != 0:
        return UNMEASURED, f"tree of {sha} unreadable: {proc.stderr.strip()[:300]}"
    return (FAIL, f"published: {proc.stdout.split()}") if proc.stdout.strip() else (PASS, f"none in {sha}")


def _check_base(root: Path, state: Path, delivery: str, head: "str | None", sha: str,
                why: str) -> "tuple[str, str]":
    if not head:
        return UNMEASURED, why
    try:
        branches = _gate_branches(state, delivery, head)
    except (OSError, ValueError, AttributeError) as exc:
        return UNMEASURED, f"gate results unreadable: {type(exc).__name__}: {exc}"
    if not branches:
        return UNMEASURED, f"no gate result with commit_sha {head}"
    if head == sha:
        return FAIL, f"published sha is the reviewed head {head}: nothing was built on it"
    code = _git("merge-base", "--is-ancestor", head, sha, cwd=root).returncode
    verdict = {0: PASS, 1: FAIL}.get(code, UNMEASURED)
    return verdict, f"merge-base --is-ancestor {head} {sha} exit {code}"


def _lane_pre_push(report: Path) -> "tuple[str | None, str]":
    """``(state, detail)`` the lane wrote in the collected report; ``None`` unless it states one known value."""
    try:
        lines = report.read_text(encoding="utf-8").split("\n")
    except (OSError, UnicodeError) as exc:
        return None, f"report unreadable: {type(exc).__name__}: {exc}"
    found = [i for i, line in enumerate(lines) if line == LANE_HEADING]
    if len(found) != 1:
        return None, f"{len(found)} '{LANE_HEADING}' sections in {report}"
    body = lines[found[0] + 1:found[0] + 3]
    if len(body) == 2 and body[0] == "" and body[1].startswith(LANE_PREFIX):
        state = body[1][len(LANE_PREFIX):]
        if state == "green" or state in LANE_RED_STATES:
            return state, f"report: {state}"
    return None, f"no known '{LANE_PREFIX.strip()}' value under '{LANE_HEADING}': {body}"


def _check_pre_push(data: Path, wt: Path, dispatch: str, sha: str) -> "tuple[str, str]":
    """The lane's reading decides; the worktree record, when still there, may only contradict it."""
    state, detail = _lane_pre_push(data / "unified_reports" / f"{dispatch}.md")
    if state is None:
        return UNMEASURED, detail
    try:
        (wt / ".vnx" / "report" / f"{dispatch}.pre-push.json").lstat()
    except FileNotFoundError:
        return (PASS if state == "green" else FAIL), f"{detail}; no worktree record"
    except OSError as exc:
        return UNMEASURED, f"{detail}; worktree record unreadable: {type(exc).__name__}: {exc}"
    record = pre_push_state(wt, dispatch, sha)[0]
    agreed = record == state
    return (PASS if agreed and state == "green" else FAIL), f"{detail}; worktree record: {record}"


def _check_published(root: Path, delivery: str, state: str, record: "dict | None") -> "tuple[str, str]":
    if state != publication_record.PUBLISHED:
        return FAIL, f"publication record state: {state}"
    if base_delivery_id(record["ref"]) != f"dispatch/{delivery}":
        return FAIL, f"record ref {record['ref']!r} is not a branch of {delivery}"
    head, detail = _remote_head(root, record["ref"])
    if head is None:
        return UNMEASURED, detail
    return (PASS if head == record["sha"] else FAIL), f"record sha {record['sha']}; {detail}"


def evidence(root: Path, dispatch: str, results: list) -> None:
    delivery = base_delivery_id(dispatch)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", dispatch) or ".." in dispatch or delivery == dispatch:
        _emit(results, "dispatch", FAIL, f"not a round id <delivery>-rK: {dispatch!r}")
        return
    pid = publication_record.project_id_for(root)
    data, wt = Path(resolve_data_root(root)), worktree_of(root, dispatch)
    head, why = _base_head(data / "state", pid, dispatch)
    state, record = publication_record.read_record(
        publication_record.record_dir(root, wt), dispatch_id=dispatch, project_id=pid)
    sha = record["sha"] if state == publication_record.PUBLISHED else ""
    if not re.fullmatch(r"[0-9a-f]{40,64}", sha):
        sha = ""
    unknown = (UNMEASURED, f"no published sha (publication record: {state})")
    _emit(results, "inputs", *_check_inputs(wt, data, delivery, int(dispatch[len(delivery) + 2:]), head, why))
    _emit(results, "inputs_not_published", *(_check_not_published(root, sha) if sha else unknown))
    _emit(results, "base", *(_check_base(root, data / "state", delivery, head, sha, why) if sha else unknown))
    _emit(results, "pre_push_green", *(_check_pre_push(data, wt, dispatch, sha) if sha else unknown))
    _emit(results, "published", *_check_published(root, delivery, state, record))
    _emit(results, "sandboxed", UNMEASURED,
          "no per-dispatch record states that the builder's argv carried the claude_sandbox block")


# --- refuse -----------------------------------------------------------------

def _lines_of(path: Path, dispatch: str) -> list:
    return [r for r in read_ndjson_strict(path, lambda raw: dispatch in raw) if isinstance(r, dict)]


def _check_receipt(state: Path, dispatch: str, reason: str) -> "tuple[str, str]":
    try:
        found = [r for r in _lines_of(state / "t0_receipts.ndjson", dispatch)
                 if r.get("dispatch_id") == dispatch and r.get("event_type") == "task_complete"]
    except (OSError, NdjsonCorruptionError) as exc:
        return UNMEASURED, f"receipts unreadable: {exc}"
    seen = [(r.get("status"), str(r.get("failure_reason"))[:200]) for r in found]
    good = seen and all(status == "failure" and why.startswith(f"{reason}:") for status, why in seen)
    return (PASS if good else FAIL), f"expected {reason}; receipts: {seen}"


def _is_zero(value: object) -> bool:
    return type(value) in (int, float) and value == 0


def _check_no_claude(pid: str, dispatch: str) -> "tuple[str, str]":
    """Positive proof only: every cost line of this dispatch is the zero line of a refused spawn."""
    ledger = caller_costs_path(pid)
    try:
        lines = [r for r in _lines_of(ledger, dispatch)
                 if r.get("project_id") == pid and str(r.get("run_id")).split(":")[-2:-1] == [dispatch]]
    except (OSError, NdjsonCorruptionError) as exc:
        return UNMEASURED, f"cost ledger unreadable: {exc}"
    if not lines:
        return FAIL, f"no cost line for {dispatch} in {ledger}"
    for line in lines:
        tokens = line.get("tokens")
        if not (line.get("cost_source") == SPAWN_REFUSED_SOURCE and line.get("usage_completeness") == "complete"
                and _is_zero(line.get("cost_usd")) and isinstance(tokens, dict)
                and all(_is_zero(tokens.get(f)) for f in TOKEN_FIELDS)):
            return FAIL, f"not a zero spawn_refused line: {json.dumps(line)[:300]}"
    return PASS, f"{len(lines)} zero line(s), {SPAWN_REFUSED_SOURCE}"


def _check_no_pr(root: Path, branch: str) -> "tuple[str, str]":
    code, out = _run(["gh", "pr", "list", "--head", branch, "--state", "all", "--json", "number"], root)
    try:
        prs = json.loads(out) if code == 0 else None
    except ValueError:  # vnx-silent-except: malformed output is reported as unmeasured below
        prs = None
    if not isinstance(prs, list):
        return UNMEASURED, f"gh pr list exit {code}: {out[:200]}"
    return (FAIL if prs else PASS), f"PRs with head {branch}: {prs}"


def _preflight(case: str, root: Path, data: Path, pid: str, dispatch: str, base_ref: str) -> "tuple[bool, str]":
    """Fire only when the refusal is certain, so the probe never starts a claude process."""
    if case == "fetch":
        head, detail = _remote_head(root, base_ref.removeprefix("origin/"))
        return head == "", detail
    try:
        lane_inputs.select_inputs(dispatch_id=dispatch, project_id=pid, data_dir=data,
                                  state_dir=data / "state", project_root=root, base_ref=base_ref)
    except lane_inputs.LaneInputsRefused as exc:
        return True, str(exc)
    return False, "lane_inputs does not refuse the planted report: the lane would spawn"


def _remove_bundle(data: Path, dispatch: str) -> "str | None":
    """Remove this probe's ``pending/<dispatch>/``; why it is still there, or ``None`` when gone."""
    bundle = data / "dispatches" / "pending" / dispatch
    try:
        if not stat.S_ISDIR(bundle.lstat().st_mode):
            return f"{bundle}: not a real directory"
        if (bundle / "instruction.md").read_bytes() != PROBE_INSTRUCTION.encode("utf-8"):
            return f"{bundle}: instruction.md is not the probe's own text"
        shutil.rmtree(bundle)
        bundle.lstat()
    except FileNotFoundError:
        # A bundle without instruction.md also lands here: only an absent directory is gone.
        return f"{bundle}: no instruction.md" if os.path.lexists(bundle) else None
    except OSError as exc:
        return f"{bundle}: {type(exc).__name__}: {exc}"
    return f"{bundle}: still there after removal"


def _cleanup(root: Path, data: Path, dispatch: str, planted: "Path | None", ref: str) -> "tuple[str, str]":
    """Remove what this probe made and nothing else."""
    left = []
    if planted is not None:
        try:
            planted.rmdir()  # only ever an empty directory
        except OSError as exc:
            left.append(f"{planted}: {exc}")
    if ref and _git("update-ref", "-d", ref, cwd=root).returncode != 0:
        left.append(ref)
    remove_dispatch_worktree_if_present(dispatch, project_root=root, data_dir=data, review_only=False)
    if worktree_of(root, dispatch).exists():
        left.append(str(worktree_of(root, dispatch)))
    if kept := _remove_bundle(data, dispatch):
        left.append(kept)
    return (FAIL, f"left behind: {left}") if left else (PASS, "probe directory, ref, worktree and spec gone")


def _fire(root: Path, data: Path, pid: str, dispatch: str, base_ref: str) -> "tuple[int | None, str]":
    # Without a path the door's plan gate closes on doubt and the spec never reaches the lane.
    paths = ({"path": f"changelog.d/{dispatch}.md", "access": "read_write", "materialize_at_cwd": False},)
    stage_spec_bundle(
        instruction_text=PROBE_INSTRUCTION, dispatch_id=dispatch, dispatch_paths=paths,
        role="backend-developer", target_slot="T1", project_id=pid, provider="claude", model="sonnet",
        base_ref=base_ref, data_dir=data, allow_headless=True, headless_reason="S9f refusal probe",
        tags=("no-track:S9f refusal probe",))
    return _run([str(root / "bin" / "vnx"), "dispatch", dispatch], root, DOOR_TIMEOUT_S, limit=None)


def _door_refusal(code: int, out: str, receipt_verdict: str) -> "str | None":
    """The door's own refusal line, or ``None`` when its exit is the lane refusal the receipt proves.

    The door also exits non-zero when the lane refuses, so only a ``REJECT`` line or a missing
    proof of the lane's refusal makes it a refusal at the door.
    """
    if code == 0:
        return None
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    rejects = [line for line in lines if re.match(r"(\[dispatch_cli\] )?REJECT\b", line)]
    if not rejects and receipt_verdict == PASS:
        return None
    last = (rejects or lines or ["no output on stderr"])[-1]
    return f"door exit {code}: {last[:600]}"


def refuse(root: Path, case: str, results: list) -> None:
    pid, data = publication_record.project_id_for(root), Path(resolve_data_root(root))
    # Not a dlv- id, so no real round collides. -r2, because the lane reads <delivery>.md only after round 1.
    delivery = f"probe-s9f-{case}-{secrets.token_hex(4)}"
    dispatch = f"{delivery}-r2"
    base_ref = f"origin/dispatch/{delivery}" if case == "fetch" else "origin/main"
    planted, ref = None, ""
    try:
        if case == "inputs":
            target = data / "unified_reports" / f"{delivery}.md"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.mkdir()
            planted = target
        ready, detail = _preflight(case, root, data, pid, dispatch, base_ref)
        if not ready:
            _emit(results, "preflight", FAIL, detail)
            return
        if case == "fetch":
            # The door resolves the base before the lane fetches it: a stale tracking ref gets past
            # the door, and the lane's fetch of the absent branch is what refuses.
            ref = f"refs/remotes/{base_ref}"
            if _git("update-ref", ref, "refs/remotes/origin/main", "", cwd=root).returncode != 0:
                ref = ""
                _emit(results, "preflight", UNMEASURED, f"cannot create the tracking ref for {base_ref}")
                return
        code, out = _fire(root, data, pid, dispatch, base_ref)
        if code is None:
            _emit(results, "door", UNMEASURED, out)
        receipt = _check_receipt(data / "state", dispatch, REASONS[case])
        if code is not None and (refusal := _door_refusal(code, out, receipt[0])):
            _emit(results, "door", FAIL, refusal)
        _emit(results, "receipt_reason", *receipt)
        _emit(results, "no_claude_process", *_check_no_claude(pid, dispatch))
        head, detail = _remote_head(root, f"dispatch/{dispatch}")
        _emit(results, "no_branch", UNMEASURED if head is None else FAIL if head else PASS, detail)
        _emit(results, "no_pr", *_check_no_pr(root, f"dispatch/{dispatch}"))
    finally:
        _emit(results, "cleanup", *_cleanup(root, data, dispatch, planted, ref))


def main(argv: "list[str] | None" = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("evidence").add_argument("--dispatch", required=True)
    commands.add_parser("refuse").add_argument("--case", choices=sorted(REASONS), required=True)
    args = parser.parse_args(argv)
    root, results = resolve_project_root(__file__), []
    try:
        if args.command == "evidence":
            evidence(root, args.dispatch, results)
        else:
            refuse(root, args.case, results)
    except (publication_record.RecordUnavailable, OSError, ValueError) as exc:
        _emit(results, "probe", UNMEASURED, f"{type(exc).__name__}: {exc}")
    return exit_code(results)


if __name__ == "__main__":
    sys.exit(main())
