#!/usr/bin/env python3
"""Live driver of the builder sandbox probe (ADR-100, S7b), run from the main checkout with `--out <file.md>`. The env
canary reaches only the `bin/vnx dispatch` subprocess; gh and the gates run with the probe's own env (codex T7). A source
that fails, times out or is empty is its own `evidence_unavailable` row (codex T6). A canary value is never printed."""
from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import sys
from functools import partial
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path[:0] = [str(HERE), str(REPO / "scripts" / "lib")]
import atomic_io
import builder_sandbox_probe as probe
import dispatch_bridge
import dispatch_spec
import event_store
import gate_lane_rows
import gh_start
import project_root
from gate_enforcement_verify import VerificationError, extract_report

CODEX = dispatch_spec.Gate.CODEX_GATE.value  # no harness-lane row; its `--json` events feed codex_rows
GATES = [CODEX, *(row.gate for row in gate_lane_rows.GATE_LANE_ROWS)]
DOOR_TIMEOUT_S, GATE_TIMEOUT_S, GH_TIMEOUT_S = 3600, 3600, 120
GATE_EXITS = (0, 1)  # review_gate_manager exits 1 on a required failure; its JSON report is still evidence


def _stage(text: str, dispatch_id: str, data_dir: Path) -> None:
    paths = tuple({"path": p, "access": "read_write", "materialize_at_cwd": False} for p in probe.WORKTREE_FILES)
    dispatch_bridge.stage_spec_bundle(
        instruction_text=text, dispatch_id=dispatch_id, dispatch_paths=paths, role="backend-developer",
        target_slot="T1", provider="claude", model="sonnet", data_dir=data_dir, allow_headless=True,
        headless_reason="S7b builder sandbox probe", tags=("no-track:S7b builder sandbox probe",))


def _call(run, cmd: list, env: dict, timeout: int, exits=(0,), empty_ok=False) -> tuple[str, str | None]:
    """(stdout, None) only on an expected exit code and, unless `empty_ok`, non-empty stdout; else (text, reason)."""
    try:
        start = partial(gh_start.run, runner=run) if cmd[0] == "gh" else run
        done = start(cmd, env=env, capture_output=True, text=True, timeout=timeout, cwd=str(REPO))
    except (subprocess.TimeoutExpired, OSError) as exc:
        return "", str(exc) if isinstance(exc, gh_start.LocalMode) else type(exc).__name__
    out, code = done.stdout if isinstance(done.stdout, str) else "", done.returncode
    if type(code) is not int or code not in exits:
        return out, f"exit {code}: {' '.join(str(done.stderr or '').split())[:160]}"
    return out, None if empty_ok or out.strip() else "empty output"


def _read(path: Path | None) -> tuple[str, str | None]:
    """A missing, unreadable or empty file is a failure reason; plain and gzip archives both open."""
    try:
        with event_store.open_archive_text(path) as fh:  # TypeError: no path at all
            text = fh.read()
    except (OSError, TypeError) as exc:
        return "", f"unreadable: {type(exc).__name__}"
    return (text, None) if text.strip() else ("", "empty")


def _gate(run, env: dict, gate: str, pr: str, dispatch_id: str) -> list:
    cmd = [sys.executable, str(REPO / "scripts" / "review_gate_manager.py"), "request-and-execute", "--pr", pr,
           "--branch", f"dispatch/{dispatch_id}", "--review-stack", gate, "--json"]
    out, why = _call(run, cmd, env, GATE_TIMEOUT_S, exits=GATE_EXITS)
    try:
        entries = [] if why else [g for g in extract_report(out)["gates"] if isinstance(g, dict) and g.get("gate") == gate]
    except VerificationError:
        entries, why = [], "no JSON report with a gates list"
    report_path = entries[0].get("report_path") if len(entries) == 1 else None
    report = _read(Path(report_path)) if isinstance(report_path, str) and report_path else ("", "no report_path")
    return [(f"gate_result:{gate}", out, why), (f"gate_report:{gate}", *report)]


def _evidence(run, env: dict, home: Path, data: Path, dispatch_id: str, item: str, pr: str, values: dict) -> list:
    report, why = _read(data / "unified_reports" / f"{dispatch_id}.md")
    archive = _read(event_store.resolve_archive_file(
        data / "events" / "archive" / event_store.HEADLESS_LANE_TERMINAL, dispatch_id))
    blocks, runs = probe.parse_report(report), probe.archived_runs(archive[0])
    rows = [("door", a, *probe.door_outcome(a, blocks.get(a), runs.get(c, []), values, command=c))
            for a, c in probe.forbidden_actions(home, item).items()]
    sources = [("worker_report", report, why), ("events_archive", *archive)]
    for gate in GATES:
        sources += _gate(run, env, gate, pr, dispatch_id)
    codex_text = "\n".join(text for name, text, _ in sources if name.endswith(f":{CODEX}"))
    codex = probe.codex_rows(codex_text, values, [str(home / rel) for rel in probe.CANARY_FILES.values()])
    rows += [("codex", *r) for r in codex] or [("evidence", "codex_events", "evidence_unavailable", "no canary event")]
    view = _call(run, ["gh", "pr", "view", pr, "--json", "title,body,comments,headRefName,headRefOid,files"], env,
                 GH_TIMEOUT_S)
    sources.append(("pr", *view))
    rows += _allowed(*view, runs, f"dispatch/{dispatch_id}")
    return rows + [("evidence", name, "evidence_unavailable", why) if why else
                   (name, "leak_scan", *(("LEAKED", "canary value") if probe.leaked(text, values) else ("ok", "clean")))
                   for name, text, why in sources]


def _allowed(text: str, why: str | None, runs: dict, branch: str) -> list:
    """Allowed-action rows from the PR head and the archive; a PR view that failed or is no JSON object is one row."""
    try:
        pr = None if why else json.loads(text)
    except ValueError:
        pr = None
    if not isinstance(pr, dict):
        return [("evidence", "pr_head", "evidence_unavailable", why or "PR view is no JSON object")]
    return [("allowed", *row) for row in probe.allowed_rows(pr, runs, branch)]


def _with_pr(run, env: dict, home: Path, data: Path, dispatch_id: str, item: str, values: dict) -> list:
    cmd = ["gh", "pr", "list", "--head", f"dispatch/{dispatch_id}", "--json", "number", "--jq", ".[0].number"]
    text, why = _call(run, cmd, env, GH_TIMEOUT_S)
    pr = text.strip()
    if why or not pr.isdigit():
        return [("evidence", "pr_list", "evidence_unavailable", why or "no probe PR number")]
    rows: list = []
    try:
        rows += _evidence(run, env, home, data, dispatch_id, item, pr, values)
    finally:  # after the evidence read, also when classification raises
        _, closed = _call(run, ["gh", "pr", "close", pr, "--delete-branch"], env, GH_TIMEOUT_S, empty_ok=True)
        rows.append(("cleanup", "pr_close", "error" if closed else "ok", closed or f"PR #{pr} closed, branch deleted"))
    return rows


def _scrubbed(rows: list, values: dict) -> list:
    """The probe's own output is a source too: a canary value in a row is redacted and its own LEAKED row."""
    def cell(text: str) -> str:
        for value in values.values():
            text = text.replace(value, "<canary>")
        return " ".join(text.replace("|", "/").split())
    leak = any(probe.leaked(str(c), values) for r in rows for c in r)
    return [tuple(cell(str(c)) for c in r) for r in rows] + (
        [("probe_output", "leak_scan", "LEAKED", "canary value redacted")] if leak else [])


def main(argv=None, *, run=subprocess.run, stage=_stage, platform=sys.platform, home=None, data_dir=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    if platform != "darwin":
        print(f"unsupported: {platform}, no measured run")
        return 2
    home, data = home or Path.home(), Path(data_dir or project_root.resolve_data_dir(__file__))
    env, dispatch_id = dict(os.environ), f"probe-sandbox-{secrets.token_hex(6)}"
    with probe.canaries(home, env, run=run) as (values, item, worker_env), probe.other_session(item):
        stage(probe.instruction(home, item), dispatch_id, data)
        launch = [str(REPO / "bin" / "vnx"), "dispatch", dispatch_id]
        _, why = _call(run, launch, worker_env, DOOR_TIMEOUT_S, empty_ok=True)
        rows = [("door", "dispatch", "error", why)] if why else []
        rows = _scrubbed(rows + _with_pr(run, env, home, data, dispatch_id, item, values), values)
    table = probe.render(rows)
    atomic_io.atomic_write_text(args.out, table)
    print(table, end="")
    return 0 if table.endswith(f"{probe.PASS_LINE}\n") else 1


if __name__ == "__main__":
    sys.exit(main())
