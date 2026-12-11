"""publication_record.py — the durable record of one lane publication (ADR-100 A5, OI-3242).

One JSON file per dispatch, ``<state dir>/publication_records/<dispatch_id>.json``: in the
project's state dir, outside every worktree, so a builder cannot write it. The lane writes
``pending`` before the push and ``published`` or ``failed`` after it, so a restart can tell
"never pushed" from "pushed, no PR yet". Anything that is not a valid record of this project
and dispatch reads as ``unknown``, and ``unknown`` never counts as published. No central-DB table.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from atomic_io import atomic_write_json

PENDING, PUBLISHED, FAILED, UNKNOWN = "pending", "published", "failed", "unknown"
FIELDS = ("dispatch_id", "project_id", "sha", "ref", "state", "updated_at")
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class RecordUnavailable(Exception):
    """The record cannot be placed or written; the publication must not start."""


def record_dir(repo_root: Path, wt_path: Path) -> Path:
    """The project's record directory; refused when it lies inside the worktree."""
    from vnx_paths import resolve_data_root  # noqa: PLC0415
    directory = (Path(resolve_data_root(repo_root)) / "state" / "publication_records").resolve()
    worktree = Path(wt_path).resolve()
    if directory == worktree or worktree in directory.parents:
        raise RecordUnavailable("record_dir_inside_worktree")
    return directory


def project_id_for(repo_root: Path) -> str:
    """The project id the lane stamps; an unresolvable id is a refusal, never a blank."""
    from vnx_paths import _resolve_state_project_id  # noqa: PLC0415
    pid = _resolve_state_project_id(Path(repo_root))
    if not pid:
        raise RecordUnavailable("project_id_unresolved")
    return pid


def _path(directory: Path, dispatch_id: str) -> Path:
    if not _ID_RE.match(dispatch_id or "") or ".." in dispatch_id:
        raise RecordUnavailable("invalid_dispatch_id")
    return Path(directory) / f"{dispatch_id}.json"


def write_record(directory: Path, *, dispatch_id: str, project_id: str, sha: str, ref: str, state: str) -> None:
    """Atomic write (temp, fsync, ``os.replace``, directory fsync); RecordUnavailable or OSError on failure."""
    if state not in (PENDING, PUBLISHED, FAILED):
        raise RecordUnavailable(f"unwritable_state: {state!r}")
    path = _path(directory, dispatch_id)
    atomic_write_json(path, {"dispatch_id": dispatch_id, "project_id": project_id, "sha": sha, "ref": ref,
                             "state": state, "updated_at": datetime.now(timezone.utc).isoformat()})
    dir_fd = os.open(str(path.parent), os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def read_record(directory: Path, *, dispatch_id: str, project_id: str) -> "tuple[str, Optional[dict]]":
    """``(state, record)``; ``(UNKNOWN, None)`` for anything that is not a valid record of ours."""
    try:
        record = json.loads(_path(directory, dispatch_id).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError, RecordUnavailable):
        return UNKNOWN, None
    if (not isinstance(record, dict) or any(not isinstance(record.get(f), str) for f in FIELDS)
            or record["project_id"] != project_id or record["dispatch_id"] != dispatch_id
            or record["state"] not in (PENDING, PUBLISHED, FAILED)):
        return UNKNOWN, None
    return record["state"], record
