"""Phase 2 of ADR-101: one resolver for the worktree and dispatch-tmp location.

Phase 1 (project id, repo root, store) is the existing path resolution and is passed in.
This module reads ``VNX_WORKTREE_ROOT`` / ``VNX_DISPATCH_TMP_ROOT`` through
``config_runtime.get(..., strict=True)`` and never falls back silently: an unset key gives the
documented default, a readable key gives its value, an unreadable configuration refuses.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple

import config_registry
import config_runtime

WORKTREE_ROOT_KEY = "VNX_WORKTREE_ROOT"
DISPATCH_TMP_ROOT_KEY = "VNX_DISPATCH_TMP_ROOT"
REASON_UNREADABLE = "worktree_root_unreadable"
REASON_PARENT_MISSING = "worktree_root_parent_missing"
REASON_CONTAINS_CHECKOUT = "worktree_root_contains_checkout"
_PLACEHOLDER = "{project}"


class WorktreeLocationError(RuntimeError):
    """A location could not be resolved; ``reason`` is the machine-readable code."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(f"{reason}: {message}")
        self.reason = reason


@dataclass(frozen=True)
class UnusableClaim:
    """A claim file that names no worktree: its file stem is the dispatch id it protects (SV-3d)."""

    file: Path
    reason: str

    @property
    def safe_id(self) -> str:
        return self.file.name[: -len(".json")]


@dataclass(frozen=True)
class WorktreeLocation:
    create_root: Path
    discovery_roots: Tuple[Path, ...]
    unusable_claims: Tuple[UnusableClaim, ...] = ()


def default_worktree_root(repo_root: Path) -> Path:
    return Path(repo_root) / ".vnx-data" / "worktrees"


def _read_key(key: str) -> str:
    try:
        value = config_runtime.get(key, strict=True)
    except Exception as exc:
        raise WorktreeLocationError(REASON_UNREADABLE, f"{key} could not be read: {exc}") from exc
    return (value or "").strip()


def _read_project_key(key: str, project_id: str, repo_root: Path) -> str:
    """``key`` as the project asked about sees it: the registry chain over that project's own store.

    Binds nothing in this process. An id no store can be written under has no project row.
    """
    from t0_context_budget import _store_resolver
    from vnx_paths import _PROJECT_ID_RE, resolve_project_data_root

    try:
        resolver = None
        if _PROJECT_ID_RE.match(project_id or ""):
            resolver = _store_resolver(resolve_project_data_root(project_id, repo_root) / "state")
        value, source = config_registry.resolve_with_source(
            key, project_id, resolver, use_default_resolver=False, strict_resolver=True)
    except Exception as exc:
        raise WorktreeLocationError(REASON_UNREADABLE, f"{key} of {project_id} could not be read: {exc}") from exc
    if source in config_registry.ERROR_SOURCES:
        raise WorktreeLocationError(REASON_UNREADABLE, f"{key} of {project_id} could not be read: {source}")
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


def _prepare(key: str, raw: str, project_id: str, *, read_only: bool = False) -> Path:
    root, parent, has_project_dir = _expand(key, raw, project_id)
    if not root.is_absolute():
        raise WorktreeLocationError(REASON_UNREADABLE, f"{key}={raw!r} is not an absolute path")
    if not parent.is_dir():
        raise WorktreeLocationError(
            REASON_PARENT_MISSING, f"{key}: storage parent {parent} does not exist (volume not mounted?)")
    if read_only:
        if _exists(root) and not root.is_dir():
            raise WorktreeLocationError(REASON_UNREADABLE, f"{key}: {root} is not a directory")
    elif has_project_dir and not root.is_dir():
        root.mkdir(mode=0o755, parents=False, exist_ok=True)
        os.chmod(root, 0o755)
    return root


def _configured_create_root(project_id: str, repo_root: Path, *, read_only: bool = False) -> Path:
    raw = (_read_project_key(WORKTREE_ROOT_KEY, project_id, repo_root) if read_only
           else _read_key(WORKTREE_ROOT_KEY))
    if not raw:
        return default_worktree_root(repo_root)
    return _prepare(WORKTREE_ROOT_KEY, raw, project_id, read_only=read_only)


def _registered_worktrees(repo_root: Path) -> "tuple[Path, list[Path]]":
    """Main checkout and the linked worktrees with a VNX name that ``git worktree list`` registers.

    No ``.git`` at or above *repo_root* means there is no repository and so nothing registered.
    Any failure to look, or of git itself, raises: it is not "no old roots".
    """
    from worktree_inventory import _NAME_KINDS  # deferred: worktree_inventory imports this module

    prefixes = tuple(prefix for prefix, _ in _NAME_KINDS)
    env = {k: v for k, v in os.environ.items() if k not in _GIT_LOCATION_ENV}
    try:
        base = Path(repo_root).resolve()
        if not any(_exists(level / ".git") for level in (base, *base.parents)):
            return base, []
        proc = subprocess.run(["git", "-C", str(base), "worktree", "list", "--porcelain"],
                              capture_output=True, text=True, timeout=30, check=False, env=env)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise WorktreeLocationError(REASON_UNREADABLE, f"git worktree list of {repo_root}: {exc}") from exc
    if proc.returncode != 0:
        raise WorktreeLocationError(
            REASON_UNREADABLE,
            f"git worktree list of {repo_root} exit {proc.returncode}: {proc.stderr.strip()}")
    listed = [Path(line[len("worktree "):]) for line in proc.stdout.splitlines()
              if line.startswith("worktree ")]
    if not listed:
        raise WorktreeLocationError(REASON_UNREADABLE, f"git worktree list of {repo_root} names no worktree")
    return listed[0], [path for path in listed[1:] if path.name.startswith(prefixes)]  # [0] is the main checkout


def _exists(path: Path) -> bool:
    """Like ``Path.exists`` but a stat that fails for another reason than absence raises."""
    try:
        path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    return True


def _read_claim_worktree(path: Path) -> "Path | str | None":
    """The worktree a claim file names; a ``str`` is why the file is unusable; None when released."""
    try:
        claim = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None  # released between the listing and the read
    except (OSError, ValueError) as exc:  # ValueError covers bad JSON and undecodable bytes
        return f"unreadable: {exc}"
    recorded = claim.get("worktree_path") if isinstance(claim, dict) else None
    if not isinstance(recorded, str) or not os.path.isabs(recorded):
        return "names no absolute worktree_path"
    return Path(recorded)


def _claimed_worktrees(repo_root: Path) -> "tuple[list[Path], list[UnusableClaim]]":
    """The worktrees named by the project's claim registry, and the claim files that name none.

    A missing registry holds no claim; an unlistable registry raises. One unusable claim file
    (empty, truncated, not an object, no absolute path) is returned, never raised: it must not
    stop discovery for the project (SV-3d, OI-3335).
    """
    from dispatch_worktree_isolation import _claim_dir  # deferred: it imports this module

    claimed: "list[Path]" = []
    unusable: "list[UnusableClaim]" = []
    try:
        registry = _claim_dir(Path(repo_root))
        names = sorted(os.listdir(registry)) if _exists(registry) else []
    except (OSError, ValueError, RuntimeError) as exc:
        raise WorktreeLocationError(REASON_UNREADABLE, f"worktree claims of {repo_root}: {exc}") from exc
    for name in names:
        if not name.endswith(".json"):
            continue
        outcome = _read_claim_worktree(registry / name)
        if isinstance(outcome, str):
            unusable.append(UnusableClaim(registry / name, outcome))
        elif outcome is not None:
            claimed.append(outcome)
    return claimed, unusable


def _refuse_root_over_checkout(worktree: Path, main_checkout: Path) -> None:
    """The parent of *worktree* may not be a root when it is or contains the main checkout."""
    root, main = worktree.parent.resolve(), main_checkout.resolve()
    if root == main or root in main.parents:
        raise WorktreeLocationError(
            REASON_CONTAINS_CHECKOUT,
            f"worktree {worktree} would make root {worktree.parent} a discovery root, "
            f"which contains the main checkout {main}")


def resolve_worktree_location(project_id: str, repo_root: Path, *, read_only: bool = False) -> WorktreeLocation:
    """Resolve create_root and discovery_roots; raises WorktreeLocationError on refusal.

    discovery_roots is the create root, the repo default when it exists, and every other root that
    still holds a registered worktree or a claim (ADR-101 decision 3). An unusable claim file does not
    stop this; it is listed in ``unusable_claims``. Such an other root that is or
    contains the main checkout refuses: everything beside the repo would count as a worktree.

    ``read_only`` creates nothing (a missing create root simply holds no worktrees) and reads the
    key from the store of ``project_id``, not from the store of the running process.
    """
    create = _configured_create_root(project_id, repo_root, read_only=read_only)
    default = default_worktree_root(repo_root)
    roots = [create]
    seen = {create.resolve()}
    if default.exists() and default.resolve() not in seen:
        seen.add(default.resolve())
        roots.append(default)
    main_checkout, registered = _registered_worktrees(repo_root)
    claimed, unusable = _claimed_worktrees(repo_root)
    for worktree in registered + claimed:
        candidate = worktree.parent
        if candidate.resolve() not in seen:
            _refuse_root_over_checkout(worktree, main_checkout)
            seen.add(candidate.resolve())
            roots.append(candidate)
    return WorktreeLocation(create_root=create, discovery_roots=tuple(roots), unusable_claims=tuple(unusable))


def _check_dispatch_id(dispatch_id: str) -> None:
    if not dispatch_id or "/" in dispatch_id or dispatch_id in (".", "..") or ".." in dispatch_id:
        raise WorktreeLocationError(REASON_UNREADABLE, f"invalid dispatch id {dispatch_id!r}")


def dispatch_tmp_dir(project_id: str, dispatch_id: str) -> Optional[Path]:
    """Per-dispatch TMPDIR path, or None when VNX_DISPATCH_TMP_ROOT is unset (inherit TMPDIR)."""
    raw = _read_key(DISPATCH_TMP_ROOT_KEY)
    if not raw:
        return None
    _check_dispatch_id(dispatch_id)
    return _prepare(DISPATCH_TMP_ROOT_KEY, raw, project_id) / dispatch_id


TMPDIR_ENV = "VNX_DISPATCH_TMPDIR"  # the lane's own TMPDIR, the scope hook's second write root


TMP_OWNER_FILE = ".vnx-tmp-owner"  # the project id the spawn writes in its TMPDIR at creation
REVIEW_SCRATCH_ID = "review-scratch"  # the codex reviewers' shared scratch parent, not a dispatch


def _tmp_project(project_id: Optional[str]) -> str:
    """The project claude_sandbox._tmp_dir uses: the given id, else the stamp's."""
    from project_scope import resolve_stamp_project_id
    return project_id or resolve_stamp_project_id()


def _tmp_marker_owner(tmp: Path) -> "tuple[Optional[str], str]":
    """``(owner, "")`` from the dir's owner marker, or ``(None, why)``: absent, symlink, unread, empty."""
    marker = tmp / TMP_OWNER_FILE
    if marker.is_symlink():
        return None, "owner marker is a symlink"
    try:
        owner = marker.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None, "no owner marker"
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"owner marker unread: {exc}"
    return (owner, "") if owner else (None, "empty owner marker")


def tmp_owner_refusal(tmp: Path, project_id: str) -> Optional[str]:
    """Why *project_id* may not remove *tmp*, or None when it provably owns it (SV-4b r1).

    With ``{project}`` in the key the path segment proves it: *tmp* sits in the project's own root.
    A root without ``{project}`` is shared by every project, so only the marker the spawn wrote
    proves it. No marker, an unreadable one or another project's keeps the dir; no other project's
    registry is ever read to decide a deletion.
    """
    raw = _read_key(DISPATCH_TMP_ROOT_KEY)
    if _PLACEHOLDER in raw:
        own_root = dispatch_tmp_root(project_id)
        if own_root is not None and os.path.dirname(os.path.realpath(tmp)) == os.path.realpath(own_root):
            return None
        return f"owner unproven: outside the root of {project_id!r}"
    owner, why = _tmp_marker_owner(tmp)
    if owner is None:
        return f"owner unproven: {why}"
    return None if owner == project_id else f"owned by {owner!r}"


def _claim_tmp(tmp: Path, project: str) -> None:
    """Claim *tmp* for *project* only when this call created it; reuse only a dir *project*'s marker names.

    ``mkdir`` without ``exist_ok`` is the exclusive claim: only the call that created the dir writes
    the marker (SV-4b r3). An existing dir is never adopted: another project's marker, no marker or
    an unreadable one refuses the spawn, so a later close cannot remove what another project wrote.
    """
    try:
        tmp.mkdir(mode=0o700)  # an OSError other than "exists" propagates: a set key that cannot be honoured refuses
    except FileExistsError:
        if tmp.is_symlink() or not tmp.is_dir():
            raise WorktreeLocationError(REASON_UNREADABLE, f"{tmp} is not a plain directory") from None
        owner, why = _tmp_marker_owner(tmp)
        if owner is None:
            raise WorktreeLocationError(
                REASON_UNREADABLE, f"{tmp} exists without an owner marker; owner unproven ({why})") from None
        if owner != project:
            raise WorktreeLocationError(REASON_UNREADABLE, f"{tmp} is owned by {owner!r}, not {project!r}") from None
        return  # a retry of the same dispatch in the same project
    from atomic_io import atomic_write_text
    try:
        atomic_write_text(tmp / TMP_OWNER_FILE, project + "\n")
    except BaseException:
        tmp.rmdir()  # still empty: the claim failed, so the dir this call created goes with it
        raise


def dispatch_tmp_env(dispatch_id: str, project_id: Optional[str] = None) -> "dict[str, str]":
    """Create the dispatch TMPDIR before the spawn; ``{}`` when the key is unset, raises when set but unusable.

    The dir is claimed by :func:`_claim_tmp`; an existing dir this project's marker does not name refuses.
    """
    if not _read_key(DISPATCH_TMP_ROOT_KEY):
        return {}
    project = _tmp_project(project_id)
    tmp = dispatch_tmp_dir(project, dispatch_id)
    _claim_tmp(tmp, project)
    return {"TMPDIR": str(tmp.resolve()), TMPDIR_ENV: str(tmp.resolve())}


def _command_env_path(dispatch_id: str, state_dir: Path) -> Path:
    _check_dispatch_id(dispatch_id)  # the state dir lies outside every builder's allowWrite (ADR-100 M1)
    return Path(state_dir).resolve() / "claude_env" / f"{dispatch_id}.sh"


def write_command_env(dispatch_id: str, state_dir: Path, tmp: str) -> Optional[Path]:
    """Write the file that gives the sandboxed commands of a claude spawn ``TMPDIR=<tmp>`` (OI-3506).

    None, with one WARNING, when it cannot be written: the spawn then starts as without the file.
    """
    import logging
    from atomic_io import atomic_write_text
    try:
        path = _command_env_path(dispatch_id, state_dir)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        atomic_write_text(path, f"export TMPDIR={shlex.quote(tmp)}\n")
        os.chmod(path, 0o600)  # atomic_write_text keeps the mode of a file that was there
    except Exception as exc:  # vnx-silent-except: this file refuses no spawn; the WARNING names what is lost
        logging.getLogger(__name__).warning(
            "command env file of %s not written, its shell commands share /tmp/claude-<uid>: %s", dispatch_id, exc)
        return None
    return path


def _remove_command_env(dispatch_id: str, state_dir: Optional[Path]) -> None:
    """Remove the file of :func:`write_command_env`; a failure is one WARNING, a leftover does no harm."""
    import logging
    try:
        if state_dir is not None:
            _command_env_path(dispatch_id, state_dir).unlink(missing_ok=True)
    except Exception as exc:  # vnx-silent-except: the close must not fail a governed dispatch; reason logged
        logging.getLogger(__name__).warning("command env file of %s kept: %s", dispatch_id, exc)


def dispatch_tmp_root(project_id: str) -> Optional[Path]:
    """The project's dir under VNX_DISPATCH_TMP_ROOT, without creating it; None when the key is unset."""
    raw = _read_key(DISPATCH_TMP_ROOT_KEY)
    if not raw:
        return None
    root, _, _ = _expand(DISPATCH_TMP_ROOT_KEY, raw, project_id)
    if not root.is_absolute():
        raise WorktreeLocationError(REASON_UNREADABLE, f"{DISPATCH_TMP_ROOT_KEY}={raw!r} is not an absolute path")
    return root


NO_PROCESS_RECORD_REFUSAL = ("no end receipt and no process record (gone or never written): liveness unproven; "
                             "check for its processes, then remove the dir by hand")


def tmp_removal_refusal(tmp: Path, tmp_root: Path, dispatch_id: str, *, project_id: str,
                        repo_root: Path, require_process_record: bool = False) -> Optional[str]:
    """Why *tmp* must stay, or None when it may go (SV-4b).

    *require_process_record* is for a dir with no end receipt (the SV-4c sweep): nothing then
    says the dispatch stopped, so an absent registry entry is no proof and the dir also needs
    at least one recorded group, all proven dead.

    It may go only when it is a plain directory (no symlink) directly inside *tmp_root*,
    *project_id* provably owns it (:func:`tmp_owner_refusal`) and ``live_process_groups``
    reports no alive, unknown or unmeasurable group for the dispatch.
    """
    from dispatch_process_registry import live_process_groups

    if tmp.is_symlink():
        return "symlink, never followed"
    if not tmp.is_dir():
        return "not a directory"
    if os.path.dirname(os.path.realpath(tmp)) != os.path.realpath(tmp_root):
        return f"outside the tmp root {tmp_root}"
    not_owned = tmp_owner_refusal(tmp, project_id)
    if not_owned:
        return not_owned
    live = live_process_groups(dispatch_id, repo_root=repo_root)
    if live:
        return (f"process group alive or unmeasurable: alive={list(live.alive)} "
                f"unknown={list(live.unknown)} unmeasurable={live.unmeasurable!r}")
    if require_process_record and not live.dead:
        return NO_PROCESS_RECORD_REFUSAL
    return None


@dataclass(frozen=True)
class TmpCleanup:
    path: Optional[str]
    removed: bool
    reason: str


def close_dispatch_tmp(dispatch_id: str, state_dir: Optional[Path], *, repo_root: Path) -> TmpCleanup:
    """Remove the dispatch TMPDIR at the close, after report, receipt and teardown (SV-4b).

    The project is stamped from ``state_dir`` as the spawn did. The dir stays, with a WARNING
    naming why, when :func:`tmp_removal_refusal` refuses or anything fails. The command env file goes
    first and whatever happens to the dir; it never changes the returned outcome.
    """
    import logging
    import shutil

    _remove_command_env(dispatch_id, state_dir)
    tmp: Optional[Path] = None
    try:
        if not _read_key(DISPATCH_TMP_ROOT_KEY):
            return TmpCleanup(None, False, "key_unset")
        import provider_switch
        stamps = provider_switch.worker_env_stamps(dispatch_id, state_dir=state_dir)
        project = _tmp_project(stamps.get(provider_switch.PROJECT_ENV))
        tmp = dispatch_tmp_dir(project, dispatch_id)
        if tmp is None or not os.path.lexists(tmp):
            return TmpCleanup(str(tmp) if tmp else None, False, "absent")
        refusal = tmp_removal_refusal(tmp, tmp.parent, dispatch_id, project_id=project, repo_root=repo_root)
        if refusal is None:
            shutil.rmtree(tmp)
            return TmpCleanup(str(tmp), True, "removed")
    except Exception as exc:  # vnx-silent-except: the close must not fail a governed dispatch; kept, reason logged
        refusal = f"error: {exc}"
    logging.getLogger(__name__).warning("dispatch tmp dir %s of %s kept: %s", tmp, dispatch_id, refusal)
    return TmpCleanup(str(tmp) if tmp else None, False, refusal)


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


def _project_id_for(repo_root: Path) -> str:
    """The id is resolved lazily: an undeterminable id yields "" and is refused by
    ``_expand`` only when the configured value needs it (``{project}``), never papered over.
    """
    try:
        from project_root import resolve_project_id
        return resolve_project_id(repo_root)
    except RuntimeError:
        return ""


def location_for(repo_root: Path) -> WorktreeLocation:
    """Create and discovery roots of the project that owns ``repo_root``."""
    return resolve_worktree_location(_project_id_for(repo_root), Path(repo_root))


def create_root_for(repo_root: Path) -> Path:
    """Create root for new worktrees; makers do not depend on the old-root measurement."""
    return _configured_create_root(_project_id_for(repo_root), Path(repo_root))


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
