"""The argv prefix of every codex review invocation (ADR-100 decision 4, amended by ADR-104).

A reviewer reads and never writes, so codex starts with ``--sandbox read-only``. The flag is
on the command line because the operator's ``~/.codex/config.toml`` may set a wider
``sandbox_mode`` and the command line wins over it.

The gate seat runs the PR's tests and pytest needs a writable temp directory: ADR-104 gives it
one, a fresh per-run scratch as an extra writable root next to the cwd (the gate worktree). ``codex_review_argv_prefix(scratch)`` is the only way to build a
``workspace-write`` prefix and it carries every key that keeps the rest closed.
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Optional, Sequence

CODEX_REVIEW_SANDBOX = "read-only"
CODEX_SCRATCH_SANDBOX = "workspace-write"
# The keys that keep workspace-write closed (ADR-104); the command line wins over the operator's file.
_CLOSED_KEYS = (
    "sandbox_workspace_write.network_access=false",
    "sandbox_workspace_write.exclude_slash_tmp=true",
    "sandbox_workspace_write.exclude_tmpdir_env_var=true",
)


def _checked_scratch(scratch: Path) -> Path:
    path = Path(scratch)
    if not path.is_absolute() or path.is_symlink() or not path.is_dir():
        raise ValueError(f"codex review scratch must be an existing absolute plain directory: {scratch!r}")
    return path


def codex_review_argv_prefix(scratch: Optional[Path] = None) -> list[str]:
    """No ``scratch``: ``--sandbox read-only``. With one (from ``make_review_scratch``):
    ``workspace-write`` with it as extra writable root, network and both temp exclusions closed. The cwd
    stays the caller's and is writable too, so the caller must spawn in a throwaway checkout."""
    if scratch is None:
        return ["codex", "exec", "--json", "--sandbox", CODEX_REVIEW_SANDBOX]
    path = _checked_scratch(scratch)
    argv = ["codex", "exec", "--json", "--sandbox", CODEX_SCRATCH_SANDBOX]
    root = json.dumps(str(path), ensure_ascii=False)  # a TOML basic string
    for key in (f"sandbox_workspace_write.writable_roots=[{root}]", *_CLOSED_KEYS):
        argv += ["-c", key]
    return argv


def default_scratch_parent(project_id: Optional[str]) -> Path:
    """The ADR-101 ``VNX_DISPATCH_TMP_ROOT`` when set, else ``~/.vnx-review-scratch``; never ``$TMPDIR``."""
    from worktree_location import dispatch_tmp_dir  # noqa: PLC0415

    configured = dispatch_tmp_dir(project_id or "default", "review-scratch")
    return configured if configured is not None else Path.home() / ".vnx-review-scratch"


def make_review_scratch(parent: Path, forbidden: Sequence[Path] = ()) -> Path:
    """A fresh 0700 directory under ``parent``; refuses one inside any ``forbidden`` tree."""
    parent = Path(parent)
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    real_parent = parent.resolve()
    for tree in forbidden:
        root = Path(tree).resolve()
        if real_parent == root or root in real_parent.parents:
            raise ValueError(f"review scratch parent {real_parent} is inside {root}")
    scratch = Path(tempfile.mkdtemp(prefix="review-", dir=str(real_parent)))
    os.chmod(scratch, 0o700)
    return scratch


def remove_review_scratch(scratch: Optional[Path]) -> None:
    """Remove a scratch directory made by ``make_review_scratch``; a failure stays visible."""
    if scratch is None:
        return
    shutil.rmtree(scratch)
