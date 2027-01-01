"""The argv prefix of every codex review invocation (ADR-100 decision 4, amended by ADR-104).

A reviewer reads and never writes, so codex starts with ``--sandbox read-only``. The flag is
on the command line because the operator's ``~/.codex/config.toml`` may set a wider
``sandbox_mode`` and the command line wins over it.

The gate seat runs the PR's tests and pytest needs a writable temp directory: ADR-104 gives it
one, a fresh per-run scratch next to the cwd. Only ``codex_review_argv_prefix(scratch)`` builds ``workspace-write``.

Read deny for restricted roots and project files: when the boundary file names any, a permission profile REPLACES
``--sandbox`` (codex ignores a profile next to that flag) and ``require_read_deny`` proves it before the start.

An MCP server runs beside that sandbox, so a review has none: no plugins, no apps, no project config, every
server off. The prefix cannot start by itself; ``closed_review_argv`` proves both and returns the argv that can.
"""
from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import tomllib
from pathlib import Path
from typing import Optional, Sequence

from codex_effort import EFFORT_KEY, CodexEffortInvalid, used_effort
from review_read_deny import ReadDeny, ReadDenyUnavailable, codex_private_deny, read_deny

logger = logging.getLogger(__name__)
CODEX_REVIEW_SANDBOX = "read-only"
CODEX_SCRATCH_SANDBOX = "workspace-write"
_CLOSED_KEYS = (
    "sandbox_workspace_write.network_access=false",
    "sandbox_workspace_write.exclude_slash_tmp=true",
    "sandbox_workspace_write.exclude_tmpdir_env_var=true",
)
_PROFILE = "vnx-review"
PROFILE_FS_KEY = f"permissions.{_PROFILE}.filesystem"
_READ_ONLY_NAMES = (".git", ".codex", ".agents", ".aws")  # what workspace-write protects by itself
_NETWORK_ROW = f"permissions.{_PROFILE}.network={{enabled=false}}"
_CONFIG_KEYS = frozenset((  # every ``-c`` key of a review, with the model and the effort of the caller
    "default_permissions", "projects", "model", EFFORT_KEY, "sandbox_workspace_write.writable_roots", *(row.partition("=")[0] for row in _CLOSED_KEYS)))
_DIGEST_SCHEMA = 1
_CHECK_TIMEOUT = 10
_CHECK_PROVEN = 42  # no exit code of codex, sh or ls, so only a check that ran to its end gives it
_CHECK = ('/bin/ls "$1" >/dev/null || exit 3; shift; '
          f'for root; do /bin/ls "$root/" >/dev/null && exit 4; /bin/cat "$root" >/dev/null && exit 4; done; exit {_CHECK_PROVEN}')

CONNECTORS_REASON = "connectors_not_closed"
_LIST_TIMEOUT = 30
# codex refuses to start on this key, because no such server is configured. Only closed_review_argv removes it.
UNPROVEN = "mcp_servers.vnx_unproven.enabled=false"


class ConnectorsNotClosed(ReadDenyUnavailable):
    """The review may not start. Names the kind of problem, never a server, a path or output of codex."""
    def __init__(self, kind: str) -> None:
        RuntimeError.__init__(self, f"{CONNECTORS_REASON}: {kind}")


def _closed_args(cwd: Path) -> list[str]:
    """No plugins, no apps, and the checkout untrusted, so codex skips the ``.codex`` folder in it."""
    here = Path(os.path.realpath(cwd))
    top = next((p for p in (here, *here.parents) if os.path.lexists(p / ".git")), here)
    rows = ",".join(f'{json.dumps(str(p), ensure_ascii=False)}={{trust_level="untrusted"}}'
                    for p in dict.fromkeys((top, here)))
    return ["--disable", "plugins", "--disable", "apps", "-c", f"projects={{{rows}}}", "-c", UNPROVEN]


def without_marker(argv: Sequence[str]) -> list[str]:
    """``argv`` without the ``UNPROVEN`` option; an argv that lacks it was not built here."""
    if UNPROVEN not in argv:
        raise ConnectorsNotClosed("the argv was not built for a review")
    at = list(argv).index(UNPROVEN)
    return [*argv[:at - 1], *argv[at + 1:]]


def _mcp_servers(argv: Sequence[str], cwd: Optional[Path], env: Optional[dict[str, str]]) -> dict[str, bool]:
    """Server name to enabled, as codex lists them with the config options of ``argv``; no model call."""
    options = [p for flag, value in zip(argv, argv[1:]) if flag in ("-c", "--disable", "--enable") for p in (flag, value)]
    try:
        with tempfile.TemporaryFile() as out:  # a file: a child that holds a pipe outlives the timeout
            done = subprocess.run([argv[0], "mcp", "list", "--json", *options], cwd=cwd, env=env, stdout=out,
                                  timeout=_LIST_TIMEOUT, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            out.seek(0)
            rows = json.load(out) if done.returncode == 0 else None
    except FileNotFoundError:
        raise  # no codex: nothing can start, and each caller already reports a missing binary
    except subprocess.TimeoutExpired:
        raise ConnectorsNotClosed("the server listing timed out") from None
    except (OSError, ValueError, RecursionError):
        raise ConnectorsNotClosed("the server listing could not be run or is not JSON") from None
    if done.returncode != 0:
        raise ConnectorsNotClosed(f"the server listing failed (exit {done.returncode})")
    if not isinstance(rows, list) or not all(isinstance(row, dict) and isinstance(row.get("name"), str)
                                             and isinstance(row.get("enabled"), bool) for row in rows):
        raise ConnectorsNotClosed("the server listing has an unknown shape")
    if not all(re.fullmatch(r"[A-Za-z0-9_-]+", row["name"]) for row in rows):
        raise ConnectorsNotClosed("a server has a name that cannot be turned off")
    on = {row["name"] for row in rows if row["enabled"]}  # a name listed twice: enabled wins
    return {row["name"]: row["name"] in on for row in rows}


def _require_known_config(argv: Sequence[str], profile: str) -> None:
    """Each ``-c`` key is one of ``_CONFIG_KEYS`` or a table of ``profile``, once, and an effort has an allowed value."""
    keys = [value.partition("=")[0] for flag, value in zip(argv, argv[1:]) if flag == "-c"]
    own = {f"permissions.{profile}.filesystem", f"permissions.{profile}.network"}
    other = [arg for arg in argv if arg.startswith(("-c", "--config")) and arg != "-c"]  # another spelling of the flag
    try:
        used_effort(argv)
    except CodexEffortInvalid as exc:
        raise ConnectorsNotClosed(str(exc)) from None
    if other or len(set(keys)) != len(keys) or set(keys) - _CONFIG_KEYS - own:
        raise ConnectorsNotClosed("the argv holds a config option that a review does not have")


def closed_review_argv(argv: Sequence[str], cwd: Optional[Path], env: Optional[dict[str, str]] = None, profile: str = _PROFILE) -> list[str]:
    """The argv to start, from one of ``codex_review_argv_prefix`` plus the caller's options. Call it right before
    each start, with its cwd and env: it turns every server off, proves that, and proves the read deny."""
    argv = without_marker(argv)
    _require_known_config(argv, profile)
    for name in _mcp_servers(argv, cwd, env):
        argv += ["-c", f"mcp_servers.{name}.enabled=false"]
    if any(_mcp_servers(argv, cwd, env).values()):
        raise ConnectorsNotClosed("a server is still enabled")
    require_read_deny(argv, cwd, env)
    return argv


def _profile_args(deny: ReadDeny, cwd: Path, scratch: Optional[Path]) -> list[str]:
    trees = () if scratch is None else (os.path.realpath(cwd), os.path.realpath(scratch))
    if trees and deny.refuses_scratch(Path(trees[1])):  # a write row there would open the root again
        raise ReadDenyUnavailable("the review scratch is in a denied root")
    table, denies = {":root": "read", **{str(p): "read" for p in deny.kept}}, {str(p): "deny" for p in (*deny.denied, *deny.private)}
    for tree in trees:
        table.update({tree: "write", **{os.path.join(tree, name): "read" for name in _READ_ONLY_NAMES}})
        denies.update({p: "deny" for name in _READ_ONLY_NAMES if deny.covers(p := os.path.join(tree, name), tree)})
    rows = ",".join(f"{json.dumps(p, ensure_ascii=False)}={json.dumps(a)}" for p, a in (table | denies).items())
    return ["-c", f'default_permissions="{_PROFILE}"', "-c", f"{PROFILE_FS_KEY}={{{rows}}}",
            "-c", _NETWORK_ROW]


def review_boundary_digest() -> str:
    """sha256 of what decides a review's boundary on any checkout: no path and no root of this machine."""
    parts = {"schema": _DIGEST_SCHEMA, "sandbox": [CODEX_REVIEW_SANDBOX, CODEX_SCRATCH_SANDBOX],
             "closed_keys": _CLOSED_KEYS, "read_only_names": _READ_ONLY_NAMES,
             "closed_args": _closed_args(Path("/")), "network": _NETWORK_ROW}  # "/" is the same everywhere
    canonical = json.dumps(parts, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def review_profile(argv: Sequence[str]) -> Optional[dict[str, str]]:
    """Path to access of the read-deny profile in ``argv``; None without a profile."""
    return next((tomllib.loads(arg)["permissions"][_PROFILE]["filesystem"]
                 for arg in argv if arg.startswith(f"{PROFILE_FS_KEY}=")), None)


def _listable(path: str) -> bool:
    try:
        if os.path.isfile(path):
            os.close(os.open(path, os.O_RDONLY))
        else:
            with os.scandir(path) as entries:  # the first name is enough: a private folder can hold very many
                next(entries, None)
    except OSError:
        return False
    return True


def sandbox_command(argv: Sequence[str], command: Sequence[str]) -> list[str]:
    """``command`` under ``codex sandbox`` with the ``-c`` options of ``argv``; no model call."""
    config = [part for flag, value in zip(argv, argv[1:]) if flag == "-c" for part in (flag, value)]
    return [argv[0], "sandbox", *config, "--", *command]


def require_read_deny(argv: Sequence[str], cwd: Optional[Path], env: Optional[dict[str, str]] = None) -> None:
    """Call right before each start, with its cwd and env. Without a profile there is nothing to prove.
    Else one ``codex sandbox`` run, no model: the cwd lists and no denied root does, or ``ReadDenyUnavailable``."""
    profile = review_profile(argv)
    if profile is None:
        return
    # A root this process cannot list proves nothing: it would fail without the profile too.
    roots = [path for path, access in profile.items() if access == "deny" and _listable(path)]
    if not roots:
        return _prove_with_canary(argv, cwd, env)
    here = os.path.realpath(cwd or Path.cwd())
    try:
        done = subprocess.run(sandbox_command(argv, ["/bin/sh", "-c", _CHECK, "check", here, *roots]),
                              cwd=here, env=env, timeout=_CHECK_TIMEOUT, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)  # a held pipe outlives the timeout
    except subprocess.TimeoutExpired:
        raise ReadDenyUnavailable("the check timed out") from None
    except (OSError, ValueError):
        raise ReadDenyUnavailable("codex could not be started for the check") from None
    if done.returncode != _CHECK_PROVEN:
        raise ReadDenyUnavailable(f"the check did not prove the read deny (exit {done.returncode})")


def _prove_with_canary(argv: Sequence[str], cwd: Optional[Path], env: Optional[dict[str, str]]) -> None:
    """No denied path can be listed: the same check on an invented file that only this check denies. A root or
    project file must be absent for that; a private folder may also be there, unlistable: it stays denied."""
    try:
        private = codex_private_deny(cwd or Path.cwd())
        skipped = {str(p) for p in (*private.denied, *private.written)}
        for path in (p for p, access in review_profile(argv).items() if access == "deny" and p not in skipped):
            with contextlib.suppress(FileNotFoundError, NotADirectoryError):
                os.stat(path)
                raise ReadDenyUnavailable("no denied root can be used for the check")
        with tempfile.TemporaryDirectory(prefix="vnx-read-deny-") as folder:
            (canary := Path(os.path.realpath(folder), "canary")).write_text("invented\n")
            row = f',{json.dumps(str(canary), ensure_ascii=False)}="deny"}}'
            require_read_deny([a[:-1] + row if a.startswith(f"{PROFILE_FS_KEY}=") else a for a in argv], cwd, env)
    except OSError:
        raise ReadDenyUnavailable("the canary could not be made or removed") from None


def codex_review_argv_prefix(scratch: Optional[Path] = None, *, cwd: Optional[Path], project_id: Optional[str] = None) -> list[str]:
    """No ``scratch``: ``--sandbox read-only``. With one (from ``make_review_scratch``):
    ``workspace-write`` with it as extra writable root, network and both temp exclusions closed. The cwd
    stays the caller's and is writable too, so the caller must spawn in a throwaway checkout.

    ``cwd`` is where codex will start (None: this process's); ``project_id``: see ``read_deny``. Roots to deny: the profile instead of the flag.
    The result holds ``UNPROVEN`` and does not start: pass it through ``closed_review_argv``."""
    deny = read_deny(cwd or Path.cwd(), project_id)
    closed = _closed_args(cwd or Path.cwd())
    if scratch is None and not deny.denied:
        return ["codex", "exec", "--json", "--sandbox", CODEX_REVIEW_SANDBOX, *closed]
    path = None if scratch is None else Path(scratch)
    if path and (not path.is_absolute() or path.is_symlink() or not path.is_dir()):
        raise ValueError(f"codex review scratch must be an existing absolute plain directory: {scratch!r}")
    if deny.denied:
        return ["codex", "exec", "--json", *_profile_args(deny, cwd or Path.cwd(), path), *closed]
    argv = ["codex", "exec", "--json", "--sandbox", CODEX_SCRATCH_SANDBOX]
    root = json.dumps(str(path), ensure_ascii=False)  # a TOML basic string
    for key in (f"sandbox_workspace_write.writable_roots=[{root}]", *_CLOSED_KEYS):
        argv += ["-c", key]
    return argv + closed


def default_scratch_parent(project_id: Optional[str]) -> Path:
    """The ADR-101 ``VNX_DISPATCH_TMP_ROOT`` when set, else ``~/.vnx-review-scratch``; never ``$TMPDIR``."""
    from worktree_location import dispatch_tmp_dir  # noqa: PLC0415
    return dispatch_tmp_dir(project_id or "default", "review-scratch") or Path.home() / ".vnx-review-scratch"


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


def _has_nofollow_chmod() -> bool:
    return os.chmod in os.supports_follow_symlinks and os.chmod in os.supports_dir_fd


def _open_dir_nofollow(path: str, dir_fd: Optional[int] = None) -> int:
    """A descriptor on the real directory at *path*, repairing a mode that lacks owner read.

    The repair is a chmod that does not follow a symlink; without platform support the EACCES stands.
    """
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        return os.open(path, flags, dir_fd=dir_fd)
    except PermissionError as exc:
        if exc.errno != errno.EACCES or not _has_nofollow_chmod():
            raise
    os.chmod(path, 0o700, dir_fd=dir_fd, follow_symlinks=False)
    return os.open(path, flags, dir_fd=dir_fd)


def _chmod_dir_nofollow(path: str, dir_fd: Optional[int] = None) -> None:
    """Owner rwx through a descriptor, so a symlink swapped in at *path* is never followed (OI-3229)."""
    try:
        fd = _open_dir_nofollow(path, dir_fd)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            return  # not a real directory: nothing to repair, rmtree unlinks it
        raise
    try:
        os.fchmod(fd, 0o700)
    finally:
        os.close(fd)


def _make_dirs_writable(root: Path) -> None:
    """Owner rwx on every real directory of the tree; this runs unsandboxed while a test may still be running.

    Each child is opened relative to its parent's descriptor. A directory that cannot be opened or
    repaired raises: the caller then logs the leftover.
    """
    _chmod_dir_nofollow(str(root))
    # os.fwalk is Unix-only and in the stdlib since Python 3.3.
    for _, names, _, parent_fd in os.fwalk(root, follow_symlinks=False):
        for name in names:
            _chmod_dir_nofollow(name, dir_fd=parent_fd)


def remove_review_scratch(scratch: Optional[Path]) -> None:
    """Never raises, the review's result wins; a leftover is logged once as ``scratch_left``."""
    if scratch is None:
        return
    try:
        try:
            shutil.rmtree(scratch)
        except OSError:
            _make_dirs_writable(scratch)
            shutil.rmtree(scratch)
    except (OSError, RecursionError) as exc:  # RecursionError: a very deep tree left by the tests
        logger.warning("codex review scratch_left: %s (%s)", scratch, exc)
