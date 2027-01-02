"""The lane copies a builder's inputs into ``.vnx/inputs/`` before the spawn (ADR-100 A2), masked."""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from pathlib import Path

import forge
import secret_patterns
from governance_receipts import base_delivery_id
from harness_run_cost import ledger_project_id
from lane_publication import _read_regular

logger = logging.getLogger(__name__)


class LaneInputsRefused(Exception):
    """Stop before the spawn. ``reason`` is ``base_fetch_failed`` or ``inputs_unavailable``."""

    def __init__(self, detail: str, reason: str = "inputs_unavailable"):
        super().__init__(f"{reason}: {secret_patterns.mask(detail)}")
        self.reason = reason


def _run(argv: "list[str]", cwd: Path, reason: str = "inputs_unavailable") -> str:
    try:
        proc = subprocess.run(argv, cwd=str(cwd), capture_output=True, text=True, errors="replace", timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        raise LaneInputsRefused(f"{' '.join(argv[:3])}: {type(exc).__name__}", reason) from exc
    if proc.returncode != 0:
        raise LaneInputsRefused(f"{' '.join(argv[:3])} exit {proc.returncode}: {proc.stderr.strip()}", reason)
    return proc.stdout


def _read(root: Path, *parts: str) -> str:
    data, why = _read_regular(root, parts)  # refuses a symlink anywhere on the way
    if data is None:
        raise LaneInputsRefused(f"{'/'.join(parts)}: {why}")
    return data.decode("utf-8", errors="replace")


def _names(directory: Path) -> "list[str]":  # unlistable raises: refused by bring_inputs
    try:
        return sorted(os.listdir(directory))
    except FileNotFoundError:
        return []


def _round_reports(data_dir: Path, delivery: str, this_round: int) -> "dict[str, str]":
    # <delivery>.md is round 0, <delivery>-rK.md is round K; a report counts when its round is below this_round.
    pattern = re.compile(re.escape(delivery) + r"(?:-r([1-9][0-9]*))?\.md")
    matches = [pattern.fullmatch(name) for name in _names(data_dir / "unified_reports")]
    return {m.string: _read(data_dir, "unified_reports", m.string)
            for m in matches if m and int(m.group(1) or 0) < this_round}


def _gate_reports(data_dir: Path, state_dir: Path, branch: str, head: str) -> "dict[str, str]":
    found = {}  # reports of the gate results recorded for exactly this branch and head
    for name in _names(state_dir / "review_gates" / "results"):
        if not (name.startswith("pr-") and name.endswith(".json")):
            continue
        text = _read(state_dir, "review_gates", "results", name)
        if head not in text:
            continue
        record = json.loads(text)  # malformed, or no object: refused by bring_inputs
        if (record.get("commit_sha"), record.get("branch")) != (head, branch) or not (report := record.get("report_path")):
            continue
        rest = Path(report).relative_to(data_dir / "unified_reports").parts  # outside the store: ValueError
        if ".." in rest:
            raise LaneInputsRefused(f"gate report path escapes the store: {report}")
        found[f"gate-{name[:-len('.json')]}.md"] = _read(data_dir, "unified_reports", *rest)
    return found


def failed_test(text: str) -> str:
    """What a FAILED or ERROR line of a CI log names (without its job, step and time), or ""."""
    return text.split(" ", 1)[1] if re.match(r"(?:FAILED|ERROR) \S", text) else ""


def _ci_part(run_id: str, workflow: str, sha: str, log: str) -> "list[str]":
    """One run in ``ci-failure.txt``: the lines that say what is wrong, then the end of its log."""
    head = f"CI run {run_id} ({workflow}) on {sha}"
    if not log.strip():
        return [head, f"CI run {run_id} shows no failing lines", ""]
    named, errors, lines = [], [], []
    for raw in secret_patterns.mask(log).splitlines():  # mask BEFORE any cut: half a key would not match
        parts = raw.split("\t", 2)  # job, step, time stamp and text
        text = re.sub(r"^\ufeff?\d{4}-\d\d-\d\dT[\d:.]+Z ?", "", parts[-1])
        line = (f"{parts[0]}\t{text}" if len(parts) == 3 else text)[:400]
        lines.append(line)
        if failed_test(text):
            named.append(line)
        elif re.match(r"E {2,}|##\[error\]|\S+\.py:\d+: ", text):
            errors.append(line)
    found = named + errors
    left_out = [f"{len(found) - 120} more such lines are left out"] if len(found) > 120 else []
    unnamed = [] if named else ["no test is named in this log"]
    return [head, *unnamed, *found[:120], *left_out, "the last 80 lines of the log:", *lines[-80:], ""]


def _ci_failure(project_root: Path, branch: str) -> "dict[str, str]":
    def gh(args: "list[str]") -> str:
        return _run(["gh", *args], project_root)

    runs = json.loads(forge.failed_runs(branch, "10", "databaseId,headSha,workflowName", run=gh))
    if runs == []:
        return {}
    sha, out, shown = runs[0]["headSha"], [], False
    red = [r for r in runs if r["headSha"] == sha]
    for run in red[:4]:
        run_id = str(int(run["databaseId"]))
        log = forge.failed_log(run_id, run=gh)
        shown = shown or bool(log.strip())
        out += _ci_part(run_id, run["workflowName"], sha, log)
    if not shown:
        raise LaneInputsRefused(f"CI run {int(runs[0]['databaseId'])} is red but shows no failing lines")
    if left_out := [str(int(r["databaseId"])) for r in red[4:]]:
        floor = "at least " if len(red) == 10 else ""  # --limit 10: more red runs of this commit may exist
        out += [f"{floor}{len(left_out)} more red runs of {sha} are left out: {', '.join(left_out)}", ""]
    return {"ci-failure.txt": "\n".join(out)}


def select_inputs(*, dispatch_id: str, project_id: str, data_dir: Path, state_dir: Path,
                  project_root: Path, base_ref: str) -> "dict[str, str]":
    """``{file name: text}`` of this delivery; nothing when the ids do not prove whose it is."""
    valid = isinstance(dispatch_id, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", dispatch_id)
    stores = {ledger_project_id(data_dir / "state"), ledger_project_id(state_dir)}
    if not valid or ".." in dispatch_id or not project_id or stores != {project_id}:
        logger.warning("lane inputs: none selected, bad dispatch id or store not of project %r", project_id)
        return {}
    delivery = base_delivery_id(dispatch_id)
    inputs = _round_reports(data_dir, delivery, int(dispatch_id[len(delivery) + 2:] or 0))
    branch = base_ref.removeprefix("origin/")
    if base_ref.startswith("origin/") and base_delivery_id(branch) == f"dispatch/{delivery}":
        head = _run(["git", "rev-parse", "--verify", f"refs/remotes/{base_ref}"], project_root).strip()
        inputs.update(_gate_reports(data_dir, state_dir, branch, head))
        inputs.update(_ci_failure(project_root, branch))
    return inputs


def _write_inputs(wt_path: Path, inputs: "dict[str, str]") -> None:
    """Mask and write each input 0444, through descriptors that never follow a symlink."""
    fds = [os.open(str(wt_path), os.O_RDONLY | os.O_DIRECTORY)]
    try:
        for part in (".vnx", "inputs"):
            if part not in os.listdir(fds[-1]):
                os.mkdir(part, dir_fd=fds[-1])
            fds.append(os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fds[-1]))
        # The directory ignores itself, so `git add -A` in any project leaves the inputs out.
        for name, text in {".gitignore": "*\n", **inputs}.items():
            if hits := secret_patterns.find(text):
                logger.warning("lane inputs: masked %s in %s", ",".join(hits), name)
            if name in os.listdir(fds[-1]):  # a re-entered worktree
                os.unlink(name, dir_fd=fds[-1])
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o444, dir_fd=fds[-1])
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                os.fchmod(fd, 0o444)  # whatever the umask
                handle.write(secret_patterns.mask(text))
    finally:
        for fd in reversed(fds):
            os.close(fd)


def bring_inputs(*, wt_path: Path, project_root: Path, base_ref: str, **selection) -> None:
    """Fetch the base, then select, mask and write. Raises :class:`LaneInputsRefused` only."""
    try:
        if base_ref.startswith("origin/"):  # a local ref or a commit sha has nothing to fetch
            name = base_ref.removeprefix("origin/")
            _run(["git", "fetch", "origin", f"+refs/heads/{name}:refs/remotes/origin/{name}"],
                 project_root, "base_fetch_failed")
        inputs = select_inputs(project_root=project_root, base_ref=base_ref, **selection)
        if inputs:
            _write_inputs(wt_path, inputs)
    except LaneInputsRefused:
        raise
    except Exception as exc:  # noqa: BLE001 — every failure is a visible refusal, never a spawn
        raise LaneInputsRefused(f"{type(exc).__name__}: {exc}") from exc
