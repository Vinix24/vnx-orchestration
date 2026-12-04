"""Phase 2 of ADR-101: one resolver for the worktree and dispatch-tmp location.

Phase 1 (project id, repo root, store) is the existing path resolution and is passed in.
This module reads ``VNX_WORKTREE_ROOT`` / ``VNX_DISPATCH_TMP_ROOT`` through
``config_runtime.get(..., strict=True)`` and never falls back silently: an unset key gives the
documented default, a readable key gives its value, an unreadable configuration refuses.
"""
from __future__ import annotations

import logging
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple

import config_runtime

WORKTREE_ROOT_KEY = "VNX_WORKTREE_ROOT"
DISPATCH_TMP_ROOT_KEY = "VNX_DISPATCH_TMP_ROOT"
REASON_UNREADABLE = "worktree_root_unreadable"
REASON_PARENT_MISSING = "worktree_root_parent_missing"
_PLACEHOLDER = "{project}"


class WorktreeLocationError(RuntimeError):
    """A location could not be resolved; ``reason`` is the machine-readable code."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(f"{reason}: {message}")
        self.reason = reason


@dataclass(frozen=True)
class WorktreeLocation:
    create_root: Path
    discovery_roots: Tuple[Path, ...]


def default_worktree_root(repo_root: Path) -> Path:
    return Path(repo_root) / ".vnx-data" / "worktrees"


def _read_key(key: str) -> str:
    try:
        value = config_runtime.get(key, strict=True)
    except Exception as exc:
        raise WorktreeLocationError(REASON_UNREADABLE, f"{key} could not be read: {exc}") from exc
    return (value or "").strip()


def _expand(key: str, raw: str, project_id: str) -> Tuple[Path, Path, bool]:
    """Return (root, storage parent, has_project_dir) for a set value."""
    if _PLACEHOLDER in raw:
        if not project_id or "/" in project_id or project_id in (".", "..") or ".." in project_id:
            raise WorktreeLocationError(REASON_UNREADABLE, f"{key}: invalid project id {project_id!r}")
        head = raw.split(_PLACEHOLDER, 1)[0]
        parent = Path(head).expanduser()
        root = Path(raw.replace(_PLACEHOLDER, project_id)).expanduser()
        return root, parent, True
    root = Path(raw).expanduser()
    return root, root.parent, False


def _prepare(key: str, raw: str, project_id: str) -> Path:
    root, parent, has_project_dir = _expand(key, raw, project_id)
    if not root.is_absolute():
        raise WorktreeLocationError(REASON_UNREADABLE, f"{key}={raw!r} is not an absolute path")
    if not parent.is_dir():
        raise WorktreeLocationError(
            REASON_PARENT_MISSING, f"{key}: storage parent {parent} does not exist (volume not mounted?)")
    if has_project_dir and not root.is_dir():
        root.mkdir(mode=0o755, parents=False, exist_ok=True)
        os.chmod(root, 0o755)
    return root


def resolve_worktree_location(project_id: str, repo_root: Path) -> WorktreeLocation:
    """Resolve create_root and discovery_roots; raises WorktreeLocationError on refusal."""
    default = default_worktree_root(repo_root)
    raw = _read_key(WORKTREE_ROOT_KEY)
    create = _prepare(WORKTREE_ROOT_KEY, raw, project_id) if raw else default
    roots = [create]
    if default != create and default.exists():
        roots.append(default)
    return WorktreeLocation(create_root=create, discovery_roots=tuple(roots))


def dispatch_tmp_root(project_id: str) -> Optional[Path]:
    """The project's dispatch-tmp root, or None when VNX_DISPATCH_TMP_ROOT is unset."""
    raw = _read_key(DISPATCH_TMP_ROOT_KEY)
    return _prepare(DISPATCH_TMP_ROOT_KEY, raw, project_id) if raw else None


def dispatch_tmp_dir(project_id: str, dispatch_id: str) -> Optional[Path]:
    """Per-dispatch TMPDIR path, or None when VNX_DISPATCH_TMP_ROOT is unset (inherit TMPDIR)."""
    raw = _read_key(DISPATCH_TMP_ROOT_KEY)
    if not raw:
        return None
    if not dispatch_id or "/" in dispatch_id or dispatch_id in (".", "..") or ".." in dispatch_id:
        raise WorktreeLocationError(REASON_UNREADABLE, f"invalid dispatch id {dispatch_id!r}")
    return _prepare(DISPATCH_TMP_ROOT_KEY, raw, project_id) / dispatch_id


TMPDIR_ENV = "VNX_DISPATCH_TMPDIR"  # the lane's own TMPDIR, the scope hook's second write root


def _own_tmp(dispatch_id: str, project_id: Optional[str]) -> Optional[Path]:
    """The dispatch's dir for the project claude_sandbox._tmp_dir uses; None when the key is unset."""
    if not _read_key(DISPATCH_TMP_ROOT_KEY):
        return None
    from project_scope import resolve_stamp_project_id
    return dispatch_tmp_dir(project_id or resolve_stamp_project_id(), dispatch_id)


def dispatch_tmp_env(dispatch_id: str, project_id: Optional[str] = None) -> "dict[str, str]":
    """Create the dispatch TMPDIR before the spawn; ``{}`` when the key is unset, raises when set but unusable."""
    tmp = _own_tmp(dispatch_id, project_id)
    if tmp is None:
        return {}
    tmp.mkdir(mode=0o700, exist_ok=True)  # an OSError propagates: a set key that cannot be honoured refuses
    if tmp.is_symlink() or not tmp.is_dir():
        raise WorktreeLocationError(REASON_UNREADABLE, f"{tmp} is not a plain directory")
    return {"TMPDIR": str(tmp.resolve()), TMPDIR_ENV: str(tmp.resolve())}


def close_dispatch_tmp(dispatch_id: str, state_dir: Optional[Path], *, repo_root: Path) -> None:
    """Remove the dispatch TMPDIR at its close (project stamped from ``state_dir``, as the spawn did).
    A live, unknown or unmeasurable process group or a failure keeps it, as a WARNING: orphan_sweep retries."""
    import shutil
    try:
        import provider_switch
        from dispatch_process_registry import live_process_groups
        stamps = provider_switch.worker_env_stamps(dispatch_id, state_dir=state_dir)
        tmp = _own_tmp(dispatch_id, stamps.get(provider_switch.PROJECT_ENV))
        if tmp is not None and tmp.is_symlink():
            raise WorktreeLocationError(REASON_UNREADABLE, f"{tmp} is a symlink, not removed")
        if tmp is not None and tmp.is_dir():
            live = live_process_groups(dispatch_id, repo_root=repo_root)  # dead groups only is falsy
            if live:
                raise WorktreeLocationError(REASON_UNREADABLE, f"process group live or unmeasurable: {live}")
            shutil.rmtree(tmp)
    except Exception as exc:  # vnx-silent-except: cleanup must not fail a governed dispatch; the sweep retries
        logging.getLogger(__name__).warning("dispatch tmp dir not removed for %s: %s", dispatch_id, exc)


def worktree_dir_for_override(override_root: str, dirname: str) -> Path:
    """Worktree path under an explicit override root (VNX_BENCH_WORKTREE_ROOT)."""
    return Path(override_root).expanduser().resolve() / dirname


def repo_root_from_worktree(path: Path) -> Path:
    """Main checkout of a worktree, derived through git (no path-name parsing)."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise WorktreeLocationError("git_common_dir_unreadable", f"{path}: {exc}") from exc
    out = proc.stdout.strip()
    if proc.returncode != 0 or not out:
        raise WorktreeLocationError(
            "git_common_dir_unreadable", f"{path}: git exit {proc.returncode}: {proc.stderr.strip()}")
    return Path(out).parent


_GIT_LOCATION_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE")


def main_checkout_via_git(path: Path) -> Optional[Path]:
    """Main checkout of the linked worktree rooted at *path*, through git (SV-1c).

    None when git cannot classify *path*: git unreachable or failing (a NUL in *path*, undecodable
    output), *path* missing, not a worktree root, the main checkout itself, or a bare common dir.
    """
    env = {k: v for k, v in os.environ.items() if k not in _GIT_LOCATION_ENV}
    try:
        proc = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--path-format=absolute",
             "--show-toplevel", "--git-dir", "--git-common-dir"],
            capture_output=True, text=True, timeout=30, check=False, env=env)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    lines = proc.stdout.splitlines()
    if proc.returncode != 0 or len(lines) != 3:
        return None
    top, git_dir, common = (Path(line.strip()).resolve() for line in lines)
    if top != Path(path).resolve() or git_dir == common or common.name != ".git":
        return None
    return common.parent


def repo_root_of_worktree(path: Path) -> Optional[Path]:
    """Main checkout through git; when git cannot classify, the repo-default layout.

    The layout fallback (``<repo>/.vnx-data/worktrees/<name>``) is the answer these callers gave
    before SV-1c, kept so an unclassifiable path is never treated worse than before.
    """
    resolved = Path(path).resolve()
    main = main_checkout_via_git(resolved)
    if main is not None:
        return main
    if resolved.parent.name == "worktrees" and resolved.parent.parent.name == ".vnx-data":
        return resolved.parent.parent.parent
    return None


def location_for(repo_root: Path) -> WorktreeLocation:
    """Create and discovery roots of the project that owns ``repo_root``.

    The project id is resolved lazily: an undeterminable id yields "" and is refused by
    ``_expand`` only when the configured value needs it (``{project}``), never papered over.
    """
    try:
        from project_root import resolve_project_id
        project_id = resolve_project_id(repo_root)
    except RuntimeError:
        project_id = ""
    return resolve_worktree_location(project_id, Path(repo_root))


def create_root_for(repo_root: Path) -> Path:
    """Create root for new worktrees of the project that owns ``repo_root``."""
    return location_for(repo_root).create_root


def configured_create_root_for(repo_root: Path) -> Optional[Path]:
    """Create root only when ``VNX_WORKTREE_ROOT`` is set; None when the key is unset."""
    if not _read_key(WORKTREE_ROOT_KEY):
        return None
    return create_root_for(repo_root)


def main(argv: Optional[list] = None) -> int:
    """CLI for shell callers: ``create-root <repo>`` or ``configured-create-root <repo>``.

    Prints the path (empty line for an unset key under ``configured-create-root``); exits 2 with
    the reason code on stderr when the location is refused.
    """
    import sys
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 2 or args[0] not in ("create-root", "configured-create-root"):
        print("usage: worktree_location.py create-root|configured-create-root <repo_root>", file=sys.stderr)
        return 64
    try:
        if args[0] == "create-root":
            out: Optional[Path] = create_root_for(Path(args[1]))
        else:
            out = configured_create_root_for(Path(args[1]))
    except WorktreeLocationError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(out if out is not None else "")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
