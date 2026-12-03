"""Reader-side view of the worktree location (scratch-volume SV-3a, ADR-101).

Every code path that reads or lists worktrees asks this module for the roots to look in. The
roots come from ``worktree_location.resolve_worktree_location(...).discovery_roots``: the create
root plus every old root that still holds worktrees. A resolver refusal
(``WorktreeLocationError``) propagates: a reader never falls back to the repo default on its own.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable, List, Optional, Tuple

from worktree_location import WorktreeLocationError, resolve_worktree_location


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


def discovery_roots(repo_root: Path, project_id: Optional[str] = None) -> Tuple[Path, ...]:
    """Resolved discovery roots for *repo_root*, create root first, without duplicates.

    A *repo_root* that is itself a linked worktree is mapped to its main checkout first, so the
    default root and the project marker are the project's, not the worktree's.
    Raises ``WorktreeLocationError`` when the location cannot be resolved.
    """
    root = main_checkout_of_worktree(repo_root) or Path(repo_root)
    pid = project_id_of(root) if project_id is None else project_id
    location = resolve_worktree_location(pid, root)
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
