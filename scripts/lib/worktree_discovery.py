"""Reader-side view of the worktree location (scratch-volume SV-3a, ADR-101).

Every code path that reads or lists worktrees asks this module for the roots to look in. The
roots come from ``worktree_location.resolve_worktree_location(...).discovery_roots``: the create
root plus every old root that still holds worktrees. A resolver refusal
(``WorktreeLocationError``) propagates: a reader never falls back to the repo default on its own.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Iterable, List, Optional, Tuple

from worktree_location import UnusableClaim, WorktreeLocation, WorktreeLocationError, resolve_worktree_location


def project_id_of(repo_root: Path) -> str:
    """Project id of a checkout: its ``.vnx-project-id`` marker, else ``VNX_PROJECT_ID``, else ""."""
    from forge_project_target import checkout_project_id

    marker = checkout_project_id(Path(repo_root))
    return marker or os.environ.get("VNX_PROJECT_ID", "").strip()


def _resolved(path: Path) -> Path:
    try:
        return Path(path).resolve()
    except OSError:
        return Path(path).absolute()


def _location(repo_root: Path, project_id: Optional[str], *, read_only: bool = False) -> WorktreeLocation:
    root = main_checkout_of_worktree(repo_root) or Path(repo_root)
    pid = project_id_of(root) if project_id is None else project_id
    return resolve_worktree_location(pid, root, read_only=read_only)


def unusable_claims(repo_root: Path, project_id: Optional[str] = None) -> Tuple[UnusableClaim, ...]:
    """The claim files of the project that name no worktree, each with its reason (SV-3d)."""
    return _location(repo_root, project_id).unusable_claims


def discovery_roots(repo_root: Path, project_id: Optional[str] = None,
                    *, read_only: bool = False) -> Tuple[Path, ...]:
    """Resolved discovery roots for *repo_root*, create root first, without duplicates.

    A *repo_root* that is itself a linked worktree is mapped to its main checkout first, so the
    default root and the project marker are the project's, not the worktree's.
    Raises ``WorktreeLocationError`` when the location cannot be resolved. ``read_only``: see
    ``resolve_worktree_location``.
    """
    location = _location(repo_root, project_id, read_only=read_only)
    seen: List[Path] = []
    for candidate in location.discovery_roots:
        resolved = _resolved(candidate)
        if resolved not in seen:
            seen.append(resolved)
    return tuple(seen)


def is_under_any(path: "Path | str", roots: Iterable[Path]) -> bool:
    """*path* (resolved when possible) lies at or below one of *roots* (already resolved)."""
    target = _resolved(Path(path))
    for root in roots:
        if target == root or root in target.parents:
            return True
    return False


REASON_SYMLINK = "worktree_is_symlink"
REASON_OUTSIDE_ROOTS = "worktree_outside_discovery_roots"
REASON_NOT_LISTED = "worktree_not_in_git_list"
REASON_LIST_UNREADABLE = "git_worktree_list_unreadable"
REASON_ROOTS_UNRESOLVED = "worktree_roots_unresolved"
REASON_UNUSABLE_CLAIM = "worktree_claim_unusable"


def git_listed_worktrees(repo_root: Path) -> Tuple[Path, ...]:
    """Resolved paths of ``git worktree list --porcelain``; raises ``OSError`` when git fails."""
    proc = subprocess.run(["git", "-C", str(repo_root), "worktree", "list", "--porcelain"],
                          capture_output=True, text=True, timeout=30, check=False)
    if proc.returncode != 0:
        raise OSError(f"git worktree list exit {proc.returncode}: {proc.stderr.strip()}")
    return tuple(_resolved(Path(line[len("worktree "):])) for line in proc.stdout.splitlines()
                 if line.startswith("worktree "))


def delete_refusal(path: "Path | str", repo_root: Path, extra_roots: Iterable[Path] = ()) -> str:
    """Why a cleaner may not delete *path* (``"<reason>: <detail>"``); ``""`` when it may (SV-3b).

    *path* is no symlink, its real path lies strictly below a resolved discovery root of
    *repo_root* (or one of *extra_roots*), and ``git worktree list`` of *repo_root* names it.
    A check that cannot be made (roots unresolved, git failing) refuses, and so does a worktree
    named ``dispatch-<id>`` of a dispatch whose claim file is unusable (SV-3d).
    """
    target = Path(path)
    if target.is_symlink():
        return f"{REASON_SYMLINK}: {target} is a symlink"
    try:
        location = _location(repo_root, None)
    except (WorktreeLocationError, OSError) as exc:
        return f"{REASON_ROOTS_UNRESOLVED}: {exc}"
    roots = tuple(dict.fromkeys(_resolved(r) for r in location.discovery_roots)) + tuple(
        _resolved(Path(r)) for r in extra_roots)
    for claim in location.unusable_claims:  # its worktree is unknown; the file name carries the dispatch id
        if target.name == f"dispatch-{claim.safe_id}" or _resolved(target).name == f"dispatch-{claim.safe_id}":
            return f"{REASON_UNUSABLE_CLAIM}: claim {claim.file} is unusable ({claim.reason}); worktree kept"
    real = _resolved(target)
    if not any(root in real.parents for root in roots):
        return f"{REASON_OUTSIDE_ROOTS}: {real} is not below {', '.join(map(str, roots))}"
    try:
        listed = git_listed_worktrees(repo_root)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"{REASON_LIST_UNREADABLE}: {exc}"
    if real not in listed:
        return f"{REASON_NOT_LISTED}: git worktree list of {repo_root} does not name {real}"
    return ""


def worktree_dirs(roots: Iterable[Path]) -> List[Path]:
    """Every immediate subdirectory of the roots that exist, in root order then name order.

    A root that cannot be listed raises ``OSError``: a blind spot is not an empty root.
    """
    found: List[Path] = []
    for root in roots:
        if not root.is_dir():
            continue
        found.extend(sorted(child for child in root.iterdir() if child.is_dir()))
    return found


def main_checkout_of_worktree(path: "Path | str") -> Optional[Path]:
    """Main checkout of the linked worktree at *path*, read from its ``.git`` file (no subprocess).

    ``.git`` holds ``gitdir: <main>/.git/worktrees/<name>``. None when *path* is not the root of a
    linked worktree or the pointer is unreadable or not of that shape.
    """
    git_entry = Path(path) / ".git"
    try:
        if not git_entry.is_file():
            return None
        text = git_entry.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    first = text.splitlines()[0].strip() if text.strip() else ""
    if not first.startswith("gitdir:"):
        return None
    gitdir = Path(first[len("gitdir:"):].strip())
    if gitdir.parent.name != "worktrees" or gitdir.parent.parent.name != ".git":
        return None
    return gitdir.parent.parent.parent
