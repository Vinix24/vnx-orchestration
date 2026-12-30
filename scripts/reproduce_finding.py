#!/usr/bin/env python3
"""Run one independent reproduction on the old and the new commit (ADR-126, decisions 4 to 6).

The new tree gets ``tests/``, the root conftest and the pytest settings of the old side, data files too, so no test
file of the repair decides the result. Each side runs twice, every run in its own proven macOS sandbox. Prints one
JSON object without any text of pytest. Exit 0 for every verdict, 2 for a refusal (``refused`` holds the reason code).
``--dispatch-id`` takes the file and the old commit from a request in ``reproduction_ledger``, and adds evidence and a line.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE / "ci"), str(HERE / "lib")]

import claude_sandbox
import red_on_base as rob
import reproduction_ledger as ledger
from env_scrub_patterns import DEFAULT_SCRUB_KEY_PATTERNS, scrub_env
from lane_publication import _read_regular
from project_root import resolve_project_id
from vnx_paths import resolve_state_dir

TEST = "tests/test_independent_reproduction.py"
# A repair that needs its own settings gives a false red, never a false `confirmed` (ADR-126, decision 5).
PYTEST_SETTINGS = ("pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml", "tox.ini", "setup.cfg", "pyproject.toml")
VERDICTS = {("red", "green"): "confirmed", ("green", "green"): "not_reproduced",
            ("red", "red"): "not_repaired", ("green", "red"): "wrong_way_round"}
REASONS = ("test_file_changed", "evidence_refused", "test_count", "parameter", "collection_error", "other_exception", "skip", "timeout", "missing_side")
# The import and the first write show that Python works in there. Without a sandbox port 9 never answers EPERM.
PROBE = """
import errno, socket, sys, pytest
def stopped(call, *args):
    try:
        call(*args)
    except OSError as exc:
        return exc.errno == errno.EPERM
open(sys.argv[1], "w")
print(stopped(open, sys.argv[2], "w"), stopped(socket.create_connection, ("127.0.0.1", 9), 5))
"""


def resolve_commits(repo: Path, old: str, new: str | None) -> dict:
    """``{side: full commit id}``; refuses an unknown commit and an old one that is no ancestor of the new one."""
    try:
        commits = {side: rob._git(repo, "rev-parse", "--verify", f"{rev}^{{commit}}", strict=True)
                   for side, rev in (("old", old), ("new", new)) if rev is not None}
    except rob.InputError as exc:
        raise rob.InputError("commit_unknown", str(exc)) from exc
    if new is not None and rob._git(repo, "merge-base", *commits.values()) != commits["old"]:
        raise rob.InputError("old_is_no_ancestor", "the sides differ by more than the repair")
    return commits


def sandbox_command(work: Path, git_dir: Path, tree: Path, folder: Path, home: Path | None = None) -> list:
    """The command that runs what follows it in the sandbox of one run, which writes only in *tree* and *folder*."""
    try:
        claude_sandbox.preflight()
        named = claude_sandbox.deny_read_paths(home)
    except claude_sandbox.LaneUnsandboxed as exc:
        raise rob.InputError("no_sandbox", str(exc)) from exc

    def rule(paths, kind="subpath") -> str:
        return " ".join(f"({kind} {json.dumps(str(path), ensure_ascii=False)})" for path in paths)

    profile, main = work / "kit" / f"{folder.name}.sb", git_dir.parent
    profile.write_text(f"""(version 1) (allow default) (deny network* appleevent-send job-creation file-write*)
(deny mach-lookup (global-name "com.apple.coreservices.launchservicesd"))
(allow file-write* {rule([tree, folder])} (literal "/dev/null"))
(deny file-read* {rule([main])})
(allow file-read* {rule([git_dir, work])})
(allow file-read-metadata {rule([main], "literal")}) ; git resolves the way to .git
(deny file-read* file-write* {rule(sorted({*named, *map(os.path.realpath, named)}))}) ; last, so it wins
""", encoding="utf-8")
    return [claude_sandbox.SANDBOX_EXEC, "-f", str(profile)]


def run_env(folder: Path, work: Path) -> dict:
    """The environment of one run: no secrets, no pytest options of the caller, an empty ``HOME`` in *folder*."""
    for name in ("home", "tmp"):
        (folder / name).mkdir(parents=True)
    env = scrub_env(os.environ, [*DEFAULT_SCRUB_KEY_PATTERNS, "PYTEST_ADDOPTS"])
    return {**env, "HOME": str(folder / "home"), "TMPDIR": str(folder / "tmp"), "PYTHONPATH": str(work / "kit")}


def prove(command: list, work: Path, folder: Path) -> None:
    """Refuse unless a write outside and a network connection both fail inside *command*."""
    argv = [*command, sys.executable, "-c", PROBE, str(folder / "probe" / "inside"), str(work / "outside")]
    try:
        env = run_env(folder / "probe", work)
        done = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        raise rob.InputError("sandbox_not_proven", str(exc)) from exc
    if done.returncode != 0 or done.stdout.strip() != "True True" or (work / "outside").exists():
        raise rob.InputError("sandbox_not_proven", f"write, network stopped: {done.stdout.strip()} {done.stderr[-500:]}")


def outcome_of(side: rob.Side, tree: Path) -> str:
    """``red``, ``green`` or one of ``REASONS`` for one run; what is not recognised is ``missing_side``."""
    if side.problems:
        if side.problems[0].startswith(f"pytest in {tree} did not complete: TimeoutExpired("):
            return "timeout"
        return "test_count" if side.problems[0].startswith(f"pytest in {tree}: exit status 5 ") else "missing_side"
    if side.collection:  # the number of tests is then unknown
        return "skip" if {o.kind for _, o in side.collection} == {rob.COLLECTION_SKIPPED} else "collection_error"
    if len(side.nodeids) != 1:
        return "test_count"
    (key, nodeid), = side.nodeids.items()
    if rob.parametrized_function(nodeid) is not None:
        return "parameter"
    outcome = rob.outcome_for(side, key, nodeid)
    failed = "red" if rob.is_assertion_failure(outcome) else "other_exception"
    kinds = {rob.PASSED: "green", rob.SKIPPED: "skip", rob.FAILED: failed, rob.ERRORED: "other_exception"}
    return kinds.get(outcome.kind, "missing_side")


def judge(outcomes: list) -> dict:
    """The verdict on the outcomes (old twice, new twice), or its first reason; without the new ones no verdict."""
    differ = "runs_differ" if outcomes[::2] != outcomes[1::2] else None
    reason = next((name for name in REASONS if name in outcomes), differ)
    side = {"old_side": "unusable" if reason else outcomes[0], "verdict": None, "reason": reason}
    verdict = {"verdict": "unusable" if reason else VERDICTS[outcomes[0], outcomes[-1]], "reason": reason}
    return side if len(outcomes) == 2 else verdict


def weigh(result: dict, independence: str) -> dict:
    """Only ``clean`` lets a verdict or an old side count (ADR-126, decision 2); the outcome per run stays."""
    word = independence if independence in ("clean", "tainted") else "unmeasured"
    refused = {"old_side" if "old_side" in result else "verdict": "unusable", "reason": word}
    return {**result, **({} if word == "clean" else refused), "independence": word}


def independence_of(_asked: dict) -> str:
    """No check of the transcript exists yet, and a check that did not run is ``unmeasured`` (ADR-126, decision 2)."""
    return "unmeasured"


def make_trees(repo: Path, work: Path, commits: dict) -> bool:
    """A tree per commit, with the test file and the old test surroundings; whether a side is missing."""
    for side, commit in commits.items():
        rob._git(repo, "worktree", "add", "--detach", str(work / side), commit, strict=True)
    refused = rob.copy_head_tests(work / "kit", work / "old", [TEST], [])
    if "new" in commits and not refused:
        shutil.rmtree(work / "new" / "tests", ignore_errors=True)  # what is left, a link too, stops the copy
        shutil.copytree(work / "old" / "tests", work / "new" / "tests", symlinks=True)
        refused = rob.copy_head_tests(work / "old", work / "new", [TEST], ["conftest.py", *PYTEST_SETTINGS])
    print(*refused.values(), file=sys.stderr)
    return bool(refused)


def check_run(work: Path, side: str, folder: Path, source: bytes, keep: dict | None) -> str | None:
    """Why the run cannot count, or ``None``; *keep* gets its files. The test can write there, so no symlink is followed."""
    reason = None
    for suffix in (".xml", ".json") if keep is not None else ():
        data, why = _read_regular(work, ("run", folder.name, f"result{suffix}"))
        if data is not None:
            keep[folder.name + suffix] = data
        elif why != "absent":
            reason = "evidence_refused"
    return reason if _read_regular(work, (side, *TEST.split("/")))[0] == source else "test_file_changed"


def reproduce(repo: Path, source: bytes, commits: dict, timeout: float, keep: dict | None = None) -> dict:
    """Prove the sandbox of each run, make the trees, run each side twice; the evidence stays in ``run`` or goes to *keep*."""
    work = Path(os.path.realpath(tempfile.mkdtemp(prefix="reproduce-finding-")))
    temporary = [work]
    try:
        (work / "kit" / "tests").mkdir(parents=True)
        (work / "kit" / TEST).write_bytes(source)
        shutil.copy(HERE / "ci" / "pytest_collection_manifest.py", work / "kit")  # the sandbox can close scripts/ci
        git_dir = Path(rob._git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir", strict=True))
        planned = [(side, work / "run" / f"{side}-{turn}") for side in commits for turn in (1, 2)]
        commands = {folder: sandbox_command(work, git_dir.resolve(), work / side, folder) for side, folder in planned}
        for folder, command in commands.items():
            prove(command, work, folder)
        missing, runs = make_trees(repo, work, commits), []
        for side, folder in planned:
            outcome = "missing_side" if missing else outcome_of(rob.run_side(
                work / side, [TEST], folder / "result", timeout, run_env(folder, work), commands[folder]), work / side)
            outcome = outcome if missing else check_run(work, side, folder, source, keep) or outcome
            junit = folder / "result.xml"
            runs.append({"run": folder.name, "outcome": outcome, "junit": str(junit) if junit.is_file() else None})
        if keep is None:
            temporary = [work / "kit", *(folder / name for _, folder in planned for name in ("home", "tmp", "probe"))]
        return {"runs": runs, **judge([run["outcome"] for run in runs])}
    finally:
        for path in (work / "old", work / "new", *temporary):
            shutil.rmtree(path, ignore_errors=True)
        rob._git(repo, "worktree", "prune")


def run_asked(dispatch_id: str, new: str | None, timeout: float) -> dict:
    """The run of a stored test file on the old commit of its request; the ``result`` line, which is then on disk."""
    repo = Path(rob._git(Path.cwd(), "rev-parse", "--show-toplevel", strict=True))
    state, project = resolve_state_dir(), resolve_project_id(repo)
    asked = ledger.asked_for(state, project, dispatch_id) if ledger.valid_id(dispatch_id) else None
    if asked is None:
        raise rob.InputError("not_asked", f"no request of {dispatch_id!r} in project {project}")
    source, why = _read_regular(state, (ledger.STORE, dispatch_id, Path(TEST).name))
    if source is None:
        raise rob.InputError("test_file_unusable", why)
    digest = hashlib.sha256(source).hexdigest()
    ledger.check_same_file(ledger.read_lines(state), asked, digest)
    commits, files = resolve_commits(repo, asked["old"], new), {}
    result = weigh(reproduce(repo, source, commits, timeout, files), independence_of(asked))
    for run in result["runs"]:
        run["junit"] = f"{run['run']}.xml" if f"{run['run']}.xml" in files else None
    name = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%S.%fZ}-{commits.get('new', 'old-side')[:12]}"
    code = "evidence_not_stored"
    try:
        evidence = ledger.store_evidence(state, dispatch_id, name, files)
        code = "ledger_write_failed"  # below, the full old commit: the request can hold a short id
        return ledger.record_result(state, {**asked, "old": commits["old"]}, {
            "new": commits.get("new"), "test_sha256": digest, "verdict": None, "old_side": None, "evidence": evidence, **result})
    except (OSError, ledger.LedgerUnreadable) as exc:
        raise rob.InputError(code, str(exc)) from exc


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    for name, kind in (("--test-file", Path), ("--old", str)):
        parser.add_argument(name, type=kind)
    parser.add_argument("--dispatch-id", help="run the stored test file of this request, in place of the two above")
    parser.add_argument("--new", help="commit with the repair; without it only the old side runs")
    parser.add_argument("--timeout", type=float, default=600.0, help="seconds per run")
    parser.add_argument("--json", action="store_true", required=True)
    args = parser.parse_args(argv)
    if [args.test_file, args.old].count(None) != (0 if args.dispatch_id is None else 2):
        parser.error("give --test-file and --old, or --dispatch-id without them")
    try:
        if args.dispatch_id is not None:
            print(json.dumps(run_asked(args.dispatch_id, args.new, args.timeout)))
            return 0
        if args.test_file.is_symlink() or not args.test_file.is_file():
            raise rob.InputError("test_file_unusable", f"{args.test_file} is no regular file")
        source = args.test_file.read_bytes()
        repo = Path(rob._git(Path.cwd(), "rev-parse", "--show-toplevel", strict=True))
        commits = resolve_commits(repo, args.old, args.new)
        result = reproduce(repo, source, commits, args.timeout)
    except (rob.InputError, ledger.Refused) as exc:  # two arguments: (reason code, detail); one: from red_on_base
        print(f"reproduce_finding: {' '.join(exc.args)}", file=sys.stderr)
        print(json.dumps({"refused": exc.args[0] if len(exc.args) == 2 else "git_failed"}))
        return 2
    print(json.dumps({"new": None, **commits, "test_sha256": hashlib.sha256(source).hexdigest(), **result}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
