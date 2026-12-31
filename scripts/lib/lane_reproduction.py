"""What the lane takes from the role ``finding-verifier`` (ADR-126 decision 3): one test file.

The role text and profile are no boundary, so the lane decides: nothing the worker committed or
changed leaves the worktree, except that file and the report every worker writes.
"""
from __future__ import annotations

import dataclasses
import hashlib
import logging
import os
import subprocess
from pathlib import Path

import dispatch_worktree_isolation as isolation
from atomic_io import atomic_write_text
from lane_publication import _read_regular
import publication_outcome
from nested_repository import IGNORE_NESTED
from reproduction_ledger import STORE, valid_id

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
        names = _git(wt_path, "diff", IGNORE_NESTED, "--name-only", "--no-renames", "-z", base_sha or "no-base") + _git(
            wt_path, "ls-files", "--others", "--exclude-standard", "-z")
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("lane reproduction: dropped paths not counted in %s: %s", wt_path, exc)
        return "unknown"
    return str(len(set(n for n in names.split("\0") if not n.startswith(LANE_OWNED)) - {"", TEST_FILE}))


def _place(state_dir: Path, dispatch_id: str, data: bytes | None) -> None:
    """Make *data* the stored file of the dispatch. The file of an earlier attempt with other bytes, or with no new file
    at all, is set aside under its own hash and never deleted: a line of the ledger may name it."""
    if not valid_id(dispatch_id):
        raise ValueError(f"invalid dispatch id {dispatch_id!r}")
    parts = (STORE, dispatch_id, Path(TEST_FILE).name)
    stored, (earlier, why) = state_dir.joinpath(*parts), _read_regular(state_dir, parts)
    if earlier is None and why != "absent":
        raise ValueError(f"file of an earlier attempt: {why}")
    if earlier is not None and earlier != data:
        os.replace(stored, stored.with_name(f"superseded-{hashlib.sha256(earlier).hexdigest()[:12]}.py"))
    if data and earlier != data:
        atomic_write_text(stored, data.decode("latin-1"), encoding="latin-1")  # latin-1 maps every byte to itself


def take_reproduction(lane_exit, *, result, dispatch_id: str, wt_path, repo_root, receipts_file, attempt_started_at, **_publish):
    """Store the test file beside the ledger, in the place of ``_enforce_push_pr`` (what only a publication
    needs is ignored); the result says so, or is a failure with its own reason. A file that could not be stored keeps the tree."""
    worked = result.status == "success"  # when not, nothing is taken, but the file of an earlier attempt still goes aside
    data, why = _read_regular(Path(wt_path), tuple(TEST_FILE.split("/")), attempt_started_at) if worked else (None, "absent")
    error = "" if data else f"reproduction_missing: no {TEST_FILE}" if why == "absent" else (
        f"reproduction_refused: {TEST_FILE}: {why if data is None else 'empty'}")
    try:
        _place(Path(receipts_file).parent, dispatch_id, data or None)
    except (OSError, ValueError) as exc:
        error = f"reproduction_store_failed: {TEST_FILE}: {exc}"
    lane_exit.disposable = worked and not error.startswith("reproduction_store_failed: ")
    dropped = _dropped_paths(wt_path, isolation.read_worktree_base_sha(dispatch_id, project_root=repo_root)[0])
    note = f"[lane-reproduction] {error or 'stored ' + TEST_FILE}; other paths dropped: {dropped}"
    logger.warning("%s dispatch=%s", note, dispatch_id)
    result = dataclasses.replace(result, completion_text=f"{result.completion_text}\n{note}")
    skipped = f"not published: {publication_outcome.SKIPPED_REPORT_ONLY}"
    result = publication_outcome.note(result, _publish.get("data_dir"), dispatch_id, skipped, attempt_started_at)
    return dataclasses.replace(result, returncode=1, status="failure", error=error) if error and worked else result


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
