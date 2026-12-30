"""Tests the merge result of one PR head and one tip of its base branch (ADR-109 decisions 1-3, 6).

The merge commit has no ref; ``pre_push_check.py`` runs on it in a worktree of its own. Only a green
record of exactly that commit and tree is a pass; whatever does not fit is ``runner_error``.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import runpy
import signal
import socket
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import monotonic, sleep
from typing import Callable, NamedTuple, Optional

from atomic_io import atomic_write_text
from env_scrub_patterns import DEFAULT_SCRUB_KEY_PATTERNS, scrub_env
from gate_worktree import create_merge_result_worktree, remove_dead_merge_result_worktrees, remove_gate_worktree
from merge_result_store import Evidence, MergeResultStore, _is_sha

LOG_DIR = "merge_result_logs"
_CHECK = Path(__file__).resolve().parents[1] / "ci" / "pre_push_check.py"
_GIT_TIMEOUT_S, _GH_TIMEOUT_S = 60, 30
RED_TAIL = "pre-push check: RED, do not push. Fix, commit, run it again."  # last line of pre_push_check.py, no cause
_IDENTITY = {f"GIT_{who}_{what}": value for who in ("AUTHOR", "COMMITTER") for what, value in (
    ("NAME", "VNX merge result"), ("EMAIL", "merge-result@vnx.invalid"), ("DATE", "2000-01-01T00:00:00Z"))}
# The check becomes the leader of the group. Its stdin is a pipe that only the runner holds: when the
# runner dies in any way, the read ends and the whole group is killed.
_LEADER = 'exec 3<&0 </dev/null; (read -r x <&3; kill -9 0) & exec 3<&-; exec "$@"'
_TYPES = {"schema": str, "head_sha": str, "tree": str, "verdict": str, "lines": list, "pre_existing": list}
_EXIT_OF = {"green": 0, "no_command": 0, "dirty": 0, "red": 1}


class MergeResultError(RuntimeError):
    """The run could not start: no row was made."""


class PullRequest(NamedTuple):
    head_sha: str
    base_branch: str
    is_open: bool


class _Stop(Exception):
    """Ends the work of a run with (state, reason); state None: somebody else ended the run."""


def read_pr_with_gh(project_root: Path, pr_number: int) -> PullRequest:
    done = subprocess.run(["gh", "pr", "view", str(pr_number), "--json", "headRefOid,baseRefName,state"],
                          cwd=project_root, capture_output=True, text=True, timeout=_GH_TIMEOUT_S, check=True)
    data = json.loads(done.stdout)
    return PullRequest(data["headRefOid"], data["baseRefName"], data["state"] == "OPEN")


def _git(root: Path, *args: str, **env: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(root), *args], stdin=subprocess.DEVNULL, capture_output=True,
                          encoding="utf-8", errors="replace", timeout=_GIT_TIMEOUT_S,
                          env={**os.environ, "GIT_TERMINAL_PROMPT": "0", **env})


def _git_ok(root: Path, *args: str, **env: str) -> str:
    done = _git(root, *args, **env)
    if done.returncode != 0:
        raise _Stop("runner_error", f"git {args[0]} exit {done.returncode}")
    return done.stdout.strip()


def _read_pair(root: Path, read_pr: Callable[[], PullRequest]) -> tuple[str, str]:
    """The head of the PR and the tip of its base branch on origin, both read once."""
    try:
        pr = read_pr()
        listed = _git(root, "ls-remote", "origin", ref := f"refs/heads/{pr.base_branch}")
    except Exception as exc:
        raise MergeResultError(f"the PR or its base cannot be read: {type(exc).__name__}") from exc
    if pr.is_open is not True:
        raise MergeResultError("the PR is not open")
    # ls-remote matches the tail of a name, so another ref can be in the answer.
    tips = [line.split("\t")[0] for line in listed.stdout.splitlines() if line.split("\t")[1:] == [ref]]
    if listed.returncode != 0 or len(tips) != 1 or not _is_sha(tips[0]) or not _is_sha(pr.head_sha):
        raise MergeResultError("the head of the PR or the tip of its base is no commit id")
    return pr.head_sha, tips[0]


def _merged_tree(root: Path, base: str, head: str) -> str:
    done = _git(root, "merge-tree", "--write-tree", "--name-only", "-z", "--no-messages", base, head)
    tree, *paths = done.stdout.split("\0")
    tree, paths = tree.strip(), [path for path in paths if path]
    # Exit 1 is also what git gives for an object that does not exist; then there is no tree id.
    if done.returncode not in (0, 1) or not _is_sha(tree):
        raise _Stop("runner_error", f"git merge-tree exit {done.returncode} without a merge")
    if done.returncode == 1:
        others = f" and {len(paths) - 5} more" if len(paths) > 5 else ""
        raise _Stop("merge_conflict", "conflict in " + ", ".join(p[-80:] for p in paths[:5]) + others)
    return tree


def read_merged_tree(root: Path, base: str, head: str) -> str:
    """``_merged_tree`` for the door: fetches the pair when a commit is missing and moves no ref."""
    if any(_git(root, "cat-file", "-e", f"{sha}^{{commit}}").returncode != 0 for sha in (base, head)):
        _git_ok(root, "fetch", "--no-tags", "--no-write-fetch-head", "origin", base, head)
    return _merged_tree(root, base, head)


def _kill_group(proc: subprocess.Popen) -> None:
    """Kill the group and wait, at most two seconds, until none of it is left."""
    for _ in range(100):
        proc.poll()
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:  # vnx-silent-except: the group is gone, which is the goal
            break
        except PermissionError:  # vnx-silent-except: macOS says this while only zombies are left
            pass
        sleep(0.02)
    proc.stdin.close()


def _read_record(path: Path, code: int) -> dict:
    """The record of the check when all of it fits the exit code; else ``runner_error``."""
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError) as exc:
        raise _Stop("runner_error", f"no readable record: {type(exc).__name__}, check exit {code}") from None
    record = record if isinstance(record, dict) else {}  # every field is missing: refused below
    verdict = record.get("verdict")
    types = {**_TYPES, **({"cause": str} if verdict == "red" else {})}
    wrong = [name for name, kind in types.items() if not isinstance(record.get(name), kind)]
    if wrong or not all(isinstance(line, str) for line in record["lines"]):
        raise _Stop("runner_error", f"record field missing or of another type: {wrong or 'lines'}")
    if (record["schema"], _EXIT_OF.get(verdict)) != ("vnx-pre-push-record/1", code):
        raise _Stop("runner_error", f"schema {record['schema']}, verdict {verdict} with check exit {code}")
    return record


def _red_line(lines: list) -> str:
    """The last filled line before the fixed text of a red check, else the last filled line."""
    filled = [line.strip() for line in lines if line.strip()]
    if RED_TAIL in filled:
        filled = filled[:filled.index(RED_TAIL)] or filled
    return filled[-1] if filled else "no output"


class _Run:
    def __init__(self, root: Path, store: MergeResultStore, run_id: str, pr_number: int, pair: tuple[str, str],
                 command: str, timeout_s: float, heartbeat_s: float, read_pr: Callable[[], PullRequest]) -> None:
        self.root, self.store, self.run_id, self.pr_number = root, store, run_id, pr_number
        self.command, self.timeout_s, self.heartbeat_s, self.read_pr = command, timeout_s, heartbeat_s, read_pr
        (self.head, self.base), self.last_beat = pair, monotonic()
        self.claim = self.worktree = self.tree = self.digest = None

    def work(self, claim: str) -> Optional[dict]:
        """The arguments of ``finish``, or None when somebody else ended the run."""
        self.claim, state, reason, live_head = claim, "pass", None, None
        try:
            live_head = self._steps()
        except _Stop as stop:
            state, reason = stop.args
        except Exception as exc:  # the name only: the text can hold a path or an argument
            state, reason = "runner_error", type(exc).__name__
        return state and dict(state=state, reason=reason, result_tree=self.tree, command_digest=self.digest,
                              live_head=live_head)

    def clean(self) -> None:
        remove_gate_worktree(self.worktree, project_root=self.root)
        remove_dead_merge_result_worktrees(self.root)

    def _steps(self) -> str:
        """All steps up to a green record; returns the head that the PR has after the test."""
        _git_ok(self.root, "fetch", "--no-tags", "--no-write-fetch-head", "origin", self.base, self.head)
        self._beat()
        self.tree = _merged_tree(self.root, self.base, self.head)
        commit = _git_ok(self.root, "commit-tree", self.tree, "-p", self.base, "-p", self.head,
                         "-m", "merge result", **_IDENTITY)
        self.worktree = create_merge_result_worktree(project_root=self.root, pr_number=self.pr_number, commit=commit)
        self._beat()
        text = self.command or runpy.run_path(str(_CHECK))["read_config_command"](self.worktree) or "default steps"
        self.digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        with tempfile.TemporaryDirectory(prefix="vnx-merge-result-") as tmp:
            path = Path(tmp) / "record.json"
            record = _read_record(path, self._check(path))
        self._judge(record, commit)
        with contextlib.suppress(Exception):  # whatever goes wrong here, the head is not read
            if _is_sha(live_head := self.read_pr().head_sha):
                return live_head
        raise _Stop("runner_error", "head_unreadable")

    def _judge(self, record: dict, commit: str) -> None:
        verdict = record["verdict"]
        if verdict == "red":
            log_dir = self.store.state_dir / LOG_DIR
            log_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            # The lines are masked by the check; the write makes the file with mode 0600.
            atomic_write_text(log_dir / f"{self.run_id}.log", "\n".join(record["lines"]) + "\n")
            raise _Stop("fail", f"{record['cause']}: {_red_line(record['lines'])}")
        if verdict != "green":
            raise _Stop("runner_error", "not_configured" if verdict == "no_command" else "dirty")
        if (record["head_sha"], record["tree"]) != (commit, self.tree):
            raise _Stop("runner_error", "tree_mismatch")

    def _beat(self) -> None:
        try:
            alive = self.store.heartbeat(self.run_id, self.claim)
        except Exception:  # vnx-silent-except: tried again at the next interval, until the age limit
            if monotonic() - self.last_beat > self.store.stale_after.total_seconds():
                raise _Stop("runner_error", "heartbeat_lost") from None
            return
        if not alive:
            raise _Stop(None, None)
        self.last_beat = monotonic()

    def _check(self, record: Path) -> int:
        """Run the check in a session of its own; its exit code, with nothing of the group left."""
        env = scrub_env(os.environ, DEFAULT_SCRUB_KEY_PATTERNS)
        env.pop("VNX_DISPATCH_ID", None)
        env["VNX_PRE_PUSH_STEP_TIMEOUT"] = str(self.timeout_s + 60)  # one clock decides: ours
        args = [sys.executable, str(_CHECK), "--repo", str(self.worktree), "--base", self.base,
                "--record", str(record), *([f"--command={self.command}"] if self.command else [])]
        with tempfile.TemporaryFile() as output:
            deadline = monotonic() + self.timeout_s
            proc = subprocess.Popen(["/bin/sh", "-c", _LEADER, "sh", *args], env=env, stdout=output,
                                    stderr=output, stdin=subprocess.PIPE, start_new_session=True)
            try:
                while (left := deadline - monotonic()) > 0:
                    try:
                        return proc.wait(timeout=min(self.heartbeat_s, left))
                    except subprocess.TimeoutExpired:
                        self._beat()
                raise _Stop("timeout", f"the test ran past its limit of {self.timeout_s:g}s")
            finally:
                _kill_group(proc)


def run_merge_result(*, project_root: Path, state_dir: Path, project_id: str, pr_number: int,
                     command: Optional[str], timeout_s: float, heartbeat_s: float, stale_after_s: float,
                     clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                     read_pr: Optional[Callable[[], PullRequest]] = None) -> Evidence:
    """Test the merge result of this PR now; the answer is what the store holds for the run.

    MergeResultError: no row was made. After that only errors of the store and interrupts reach the caller."""
    if not all(0 < limit < float("inf") for limit in (timeout_s, heartbeat_s, stale_after_s)):
        raise ValueError("timeout_s, heartbeat_s and stale_after_s must be positive and finite")
    root = Path(project_root).resolve()
    read_pr = read_pr or (lambda: read_pr_with_gh(root, pr_number))
    store = MergeResultStore(state_dir, project_id, clock, timedelta(seconds=stale_after_s),
                             os.getpid(), socket.gethostname())
    store.recover()
    remove_dead_merge_result_worktrees(root)
    pair = _read_pair(root, read_pr)
    run_id = store.create(pr_number, *pair)
    command = command if (command or "").strip() else ""
    run = _Run(root, store, run_id, pr_number, pair, command, timeout_s, heartbeat_s, read_pr)
    try:
        claim = store.claim(run_id)
        outcome = run.work(claim) if claim else None
        if outcome:
            store.finish(run_id, claim, **outcome)
    except (KeyboardInterrupt, SystemExit) as exc:
        run.clean()
        try:
            store.cancel(run_id, f"runner stopped by {type(exc).__name__}")
        finally:
            raise exc
    finally:
        run.clean()
    return store.run(run_id)._replace(run_id=run_id)
