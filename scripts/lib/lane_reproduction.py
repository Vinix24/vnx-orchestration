"""What the lane takes from the role ``finding-verifier`` (ADR-126 decision 3): one test file.

The role text and profile are no boundary, so the lane decides: nothing the worker committed or
changed leaves the worktree, except that file and the report every worker writes.
"""
from __future__ import annotations

import dataclasses
import logging
import subprocess
from pathlib import Path

import dispatch_worktree_isolation as isolation
from atomic_io import atomic_write_text
from lane_publication import _ID_RE, _read_regular

VERIFIER_ROLE = "finding-verifier"
TEST_FILE, LANE_OWNED = "tests/test_independent_reproduction.py", (".vnx/report/", ".vnx/inputs/")
logger = logging.getLogger(__name__)


def is_verifier(role) -> bool:
    return (role or "").strip().lower() == VERIFIER_ROLE


def _git(wt_path, *args: str) -> str:
    command = ["git", "--no-replace-objects", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"]
    return subprocess.run([*command, "-C", str(wt_path), *args], check=True, capture_output=True, text=True,
                          errors="replace", timeout=30).stdout


def _dropped_paths(wt_path, base_sha) -> str:
    """How many other paths differ from the base, committed or not; ``unknown`` when git cannot say."""
    try:
        names = _git(wt_path, "diff", "--name-only", "--no-renames", "-z", base_sha or "no-base") + _git(
            wt_path, "ls-files", "--others", "--exclude-standard", "-z")
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("lane reproduction: dropped paths not counted in %s: %s", wt_path, exc)
        return "unknown"
    return str(len(set(n for n in names.split("\0") if not n.startswith(LANE_OWNED)) - {"", TEST_FILE}))


def take_reproduction(lane_exit, *, result, dispatch_id: str, wt_path, repo_root, receipts_file, attempt_started_at, **_publish):
    """Store the test file beside the ledger, in the place of ``_enforce_push_pr`` (what only a publication
    needs is ignored); the result says so, or is a failure with its own reason. A file that could not be stored keeps the tree."""
    data, why = _read_regular(Path(wt_path), tuple(TEST_FILE.split("/")), attempt_started_at)
    error = "" if data else f"reproduction_missing: no {TEST_FILE}" if why == "absent" else (
        f"reproduction_refused: {TEST_FILE}: {why if data is None else 'empty'}")
    if data:
        try:
            if not _ID_RE.match(dispatch_id or "") or ".." in dispatch_id:
                raise ValueError(f"invalid dispatch id {dispatch_id!r}")
            stored = Path(receipts_file).parent / "reproductions" / dispatch_id / Path(TEST_FILE).name
            atomic_write_text(stored, data.decode("latin-1"), encoding="latin-1")  # latin-1 maps every byte to itself
        except (OSError, ValueError) as exc:
            error = f"reproduction_store_failed: {TEST_FILE}: {exc}"
    lane_exit.disposable = not error.startswith("reproduction_store_failed: ")
    dropped = _dropped_paths(wt_path, isolation.read_worktree_base_sha(dispatch_id, project_root=repo_root)[0])
    note = f"[lane-reproduction] {error or 'stored ' + TEST_FILE}; other paths dropped: {dropped}"
    logger.warning("%s dispatch=%s", note, dispatch_id)
    result = dataclasses.replace(result, completion_text=f"{result.completion_text}\n{note}")
    return dataclasses.replace(result, returncode=1, status="failure", error=error) if error else result


def release_commits(dispatch_id: str, wt_path, project_root) -> None:
    """Point HEAD at the base, so the review-seat teardown sees no commit to keep; the tree stays as it is
    for that teardown to archive and reset. A failure is logged, and the teardown then keeps the tree."""
    base_sha, why = isolation.read_worktree_base_sha(dispatch_id, project_root=project_root)
    try:
        if not base_sha:
            raise ValueError(why)
        _git(wt_path, "update-ref", "--no-deref", "HEAD", base_sha)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        logger.warning("lane reproduction: HEAD not released dispatch=%s: %s", dispatch_id, exc)
