"""publication_outcome.py — where a build round ends: on the remote, or failed with a reason.

After the lane's publication steps the remote branch must hold exactly the head of the
worktree, or the dispatch is failed. The remote itself is asked; no publish result, worktree
state or remote-tracking ref is taken as proof. An unreadable answer is never a success.
"""

from __future__ import annotations

import dataclasses
import logging
import subprocess
from pathlib import Path
from typing import Optional

import lane_publication as lane
from nested_repository import IGNORE_NESTED, find_nested_repository

NOTHING = "nothing to publish"
NOT_PUBLISHED = "lane_not_published"
OUTCOME_UNKNOWN = "publication_outcome_unknown"  # new code: the remote or the head could not be read
SKIPPED_REPORT_ONLY = "publication_skipped_report_only"  # new code: a dispatch that only reports
MAX_PATHS = 5

logger = logging.getLogger(__name__)


def remote_head(wt_path: Path, remote_url: Optional[str], ref: str) -> "tuple[bool, str, str]":
    """``(answered, sha, why)``; an answered remote without the branch gives ``sha == ""``."""
    if not remote_url or remote_url.startswith("-"):
        return False, "", "remote_url_unresolved"
    with lane._trusted_bare(wt_path) as (env, _hooks, tmp, error):
        if error:
            return False, "", error
        out, why = lane._ls_remote(env, tmp, remote_url)
    if out is None:
        return False, "", why
    rows = [line.split("\t") for line in out.splitlines()]
    found = [row[0] for row in rows if len(row) == 2 and row[1] == f"refs/heads/{ref}"]
    return True, found[0] if found else "", ""


def _left_uncommitted(wt_path: Path) -> str:
    """The tracked paths that are still changed, at most ``MAX_PATHS``; says so when git cannot tell."""
    if find_nested_repository(wt_path) is not None:
        return "uncommitted: not read (nested repository)"
    proc = lane._git("-c", "core.fileMode=false", "-c", "core.autocrlf=input", "-c", "core.quotePath=false",
                     "status", "--porcelain", "--untracked-files=no", IGNORE_NESTED, cwd=wt_path)
    if proc.returncode != 0:
        return "uncommitted: unreadable"
    paths = [line[3:] for line in proc.stdout.splitlines()]
    more = f" (+{len(paths) - MAX_PATHS} more)" if len(paths) > MAX_PATHS else ""
    return f"uncommitted: {', '.join(paths[:MAX_PATHS])}{more}" if paths else ""


def judge(wt_path: Path, base_sha: Optional[str], remote_url: Optional[str], ref: str) -> "tuple[str, str, str]":
    """``(line, code, detail)``; *code* is ``""`` only when published or nothing was there to publish."""
    try:
        head = lane._git("rev-parse", "HEAD", cwd=wt_path)
        sha = head.stdout.strip()
        if head.returncode != 0 or not lane._SHA_RE.fullmatch(sha):
            return "not published", OUTCOME_UNKNOWN, "the head of the worktree is unreadable"
        if sha == base_sha:
            return NOTHING, "", ""
        answered, there, why = remote_head(wt_path, remote_url, ref)
        if not answered:
            return "not published", OUTCOME_UNKNOWN, f"commit {sha[:12]}: the remote could not be read ({why})"
        if there == sha:
            return f"published {sha[:12]}", "", ""
        holds = there[:12] if there else "no such branch"
        detail = f"HEAD {sha[:12]}, remote {ref} holds {holds}"
        left = _left_uncommitted(wt_path)
        return "not published", NOT_PUBLISHED, f"{detail}; {left}" if left else detail
    except (OSError, subprocess.SubprocessError) as exc:
        return "not published", OUTCOME_UNKNOWN, f"git failed: {type(exc).__name__}"


def keeps_tree(result) -> bool:
    """True when the outcome is unknown: the commit stays in the worktree, which is not removed."""
    return OUTCOME_UNKNOWN in str(getattr(result, "error", None) or "")


def note(result, data_dir, dispatch_id: str, line: str, attempt_started_at=None):
    """Put the outcome line in the result and in the collected report, when this attempt has one."""
    path = Path(data_dir or "") / "unified_reports" / f"{dispatch_id}.md"
    try:
        from governance_emit import report_predates_attempt  # noqa: PLC0415
        if data_dir is not None and path.exists() and not (
                attempt_started_at is not None and report_predates_attempt(path, attempt_started_at)):
            from atomic_io import atomic_write_text  # noqa: PLC0415
            atomic_write_text(path, f"{path.read_text(encoding='utf-8')}\n\npublication: {line}\n")
    except (OSError, UnicodeError) as exc:  # vnx-silent-except: the line also stands in the result and receipt
        logger.warning("publication outcome: report line failed dispatch=%s: %s", dispatch_id, exc)
    return dataclasses.replace(result, completion_text=f"{result.completion_text}\n[lane-publication] publication: {line}")


def _event(data_dir, terminal: Optional[str], dispatch_id: str, line: str, error: str) -> None:
    if not terminal:
        return
    try:
        from event_store import EventStore  # noqa: PLC0415
        store = EventStore(events_dir=Path(data_dir) / "events" if data_dir is not None else None)
        store.append(terminal, {"type": "lane_publication", "data": {"outcome": line, "reason": error}},
                     dispatch_id=dispatch_id)
    except Exception as exc:  # vnx-silent-except: a recorder; the receipt and result carry the failure
        logger.warning("publication outcome: event failed dispatch=%s: %s", dispatch_id, exc)


def settle(result, *, wt_path, base_sha, remote_url, ref, dispatch_id, receipts_file,
           data_dir=None, provider=None, terminal=None, attempt_started_at=None):
    """Hold *result* against the remote: a success that is not there becomes a failure with its code."""
    line, code, detail = judge(wt_path, base_sha, remote_url, ref)
    failed = result.status != "success"
    error = str(result.error or "")
    # A failed push may have landed: an unreadable remote then makes the outcome unknown too.
    if code and (not failed or (code == OUTCOME_UNKNOWN and result.pushed is not False)):
        error = "; ".join(part for part in (error, f"{code}: {detail}") if part)  # an earlier code stays first
        from pr_enforcement import _record_corrective_receipt  # noqa: PLC0415
        _record_corrective_receipt(dispatch_id=dispatch_id, branch=ref, reason=error, receipts_file=receipts_file,
                                   kind=code, provider=provider, terminal=terminal)
        result = dataclasses.replace(result, returncode=1, status="failure", error=error)
    if code:
        line = f"not published: {error}"
    if result.status != "success":
        _event(data_dir, terminal, dispatch_id, line, error)
    return note(result, data_dir, dispatch_id, line, attempt_started_at)
