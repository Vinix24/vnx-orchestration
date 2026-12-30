"""lane_commit.py: the lane commits what a sandboxed codex builder left in its worktree (ADR-100).

The builder cannot write in ``.git``, so the lane commits after the run with a git of its own: the
bare repository of ``lane_publication._trusted_bare``, a temporary index and an environment built
from nothing. No hook, filter or setting of the checkout runs. Every doubt is a ``LaneCommitRefused``
that leaves HEAD, the index and the files as they were.

BILLING SAFETY: No Anthropic SDK. CLI-only (git via subprocess).
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable, Optional

import lane_publication
import secret_patterns
import worker_permissions

GIT_TIMEOUT_S = 120
MAX_NAMES = 20
_GITLINK = "160000"


class LaneCommitRefused(Exception):
    """Nothing was committed; ``reason`` is the code for the receipt."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


@dataclass(frozen=True)
class CommitInputs:
    """What the lane reads before the worker starts, so that the worker cannot change it."""
    git_dir: str
    objects: str
    author: str
    email: str
    subject: str


def read_inputs(*, project_root: Path, wt_path: Path, instruction: str, dispatch_id: str) -> CommitInputs:
    """The git dirs of the worktree, the project's identity and the subject; refuses without an identity."""
    dirs = lane_publication._git("rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir", cwd=wt_path)
    found = dirs.stdout.splitlines()
    if dirs.returncode != 0 or len(found) != 2:
        raise LaneCommitRefused("git_dir_unresolved")
    who = [lane_publication._git("config", "--get", name, cwd=project_root).stdout.strip()
           for name in ("user.name", "user.email")]
    if not all(who):
        raise LaneCommitRefused("no_identity", "the project has no user.name or no user.email")
    titles = (line[2:].strip() for line in instruction.splitlines() if line.startswith("# "))
    subject = next(titles, "")[:lane_publication.PR_TITLE_MAX_CHARS].strip()
    return CommitInputs(found[0], str(Path(found[1]) / "objects"), *who, subject or f"dispatch({dispatch_id})")


def write_rule(role: Optional[str], dispatch_paths: "list[str]", *, state_dir: Optional[Path] = None) -> "Callable[[str], bool]":
    """Read before the worker: the ``path:access`` *dispatch_paths* bind, the role only while the write hook is on."""
    profile = worker_permissions.PermissionProfile(role or "")  # an empty write scope: no limit by role
    if worker_permissions.worker_permission_enforcement_enabled(state_dir=state_dir):
        try:
            profile = worker_permissions.resolve_worker_profile(role)
        except worker_permissions.UnknownRoleError:
            profile = worker_permissions.default_code_worker_profile()
        except worker_permissions.PermissionPolicyRefused as exc:
            raise LaneCommitRefused("permission_policy_refused", exc.reason) from exc
    scope = worker_permissions.resolve_dispatch_write_scope(dispatch_paths)
    return lambda name: worker_permissions.match_file_write_scope(name, profile, scope)


def names_text(names: "list[str]") -> str:
    """At most ``MAX_NAMES`` names, quoted (a name can hold a newline) and masked."""
    more = f" (+{len(names) - MAX_NAMES} more)" if len(names) > MAX_NAMES else ""
    return secret_patterns.mask(", ".join(repr(name) for name in names[:MAX_NAMES])) + more


class _Git:
    """Git in *cwd* with a fixed environment and no hooks; an exit code outside *ok* is a refusal."""

    def __init__(self, cwd: Path, hooks: Path, env: "dict[str, str]") -> None:
        self.cwd, self.hooks, self.env = cwd, hooks, env

    def __call__(self, *args: str, stdin: bytes = b"", ok: "tuple[int, ...]" = (0,)) -> bytes:
        proc = subprocess.run(
            ["git", "--no-replace-objects", "--literal-pathspecs", "-c", f"core.hooksPath={self.hooks}",
             "-c", "core.fsmonitor=false", *args],
            cwd=self.cwd, env=self.env, input=stdin, capture_output=True, timeout=GIT_TIMEOUT_S)
        if proc.returncode not in ok:
            why = secret_patterns.mask(proc.stderr.decode("utf-8", "replace").strip()[:400])
            raise LaneCommitRefused("commit_git_failed", f"git {args[0]} rc={proc.returncode}: {why}")
        return proc.stdout

    def names(self, *args: str) -> "list[str]":
        return [os.fsdecode(name) for name in self(*args).split(b"\0") if name]

    def changed(self, *args: str) -> "list[str]":
        """The paths of a ``--raw -z`` diff; a submodule on either side is a refusal."""
        # The submodule's own status is not asked: that would run git with the builder's configuration.
        rows = self.names(*args[:1], "--raw", "-z", "--no-renames", "--ignore-submodules=dirty", *args[1:])
        links = [name for meta, name in zip(rows[::2], rows[1::2]) if _GITLINK in meta.lstrip(":").split()[:2]]
        if links:
            raise LaneCommitRefused("nested_repository", names_text(links))
        return rows[1::2]


def _is_lane_path(name: str) -> bool:
    return PurePosixPath(name).parts[0].casefold() == ".vnx"


def _lines(names: "list[str]") -> bytes:
    return b"\0".join(map(os.fsencode, names))


def _refuse_filtered(git: _Git, chosen: "list[str]") -> None:
    """No filter runs here, so the raw content of a file with one would land in the commit."""
    fields = git("check-attr", "--stdin", "-z", "filter", stdin=_lines(chosen)).split(b"\0")
    if fields[:-1:3] != list(map(os.fsencode, chosen)):
        raise LaneCommitRefused("commit_git_failed", "git check-attr did not answer for every path")
    if found := [name for name, value in zip(chosen, fields[2::3]) if value not in (b"unspecified", b"unset")]:
        raise LaneCommitRefused("filter_attribute", names_text(found))


def _newly_ignored(git: _Git, base: Path) -> "list[str]":
    """The new files an ignore rule of this run hides; *base* gets the ``.gitignore`` files of the base."""
    ignored = [name for name in git.names("ls-files", "--others", "--ignored", "--exclude-standard", "-z")
               if not _is_lane_path(name)]
    if not ignored:
        return []
    base.mkdir()
    rules = [name for name in git.names("ls-files", "-z") if PurePosixPath(name).name == ".gitignore"]
    git("checkout-index", f"--prefix={base}/", "-z", "--stdin", stdin=_lines(rules))
    before = _Git(base, git.hooks, {**git.env, "GIT_WORK_TREE": str(base)})
    # check-ignore refuses literal pathspecs, so "./" keeps a name that starts with ":" a name. Exit code 1: no match.
    old = set(before("--no-literal-pathspecs", "check-ignore", "--no-index", "--stdin", "-z", ok=(0, 1),
                     stdin=_lines([f"./{name}" for name in ignored])).split(b"\0"))
    return [name for name in ignored if os.fsencode(f"./{name}") not in old]


def _select(git: _Git, wt_path: Path, allowed: "Callable[[str], bool]") -> "tuple[list[str], list[str]]":
    """``(paths to commit, new files left out)`` for the index that holds the base."""
    def goes_in(name: str) -> bool:
        return not _is_lane_path(name) and allowed(name)

    links = [row.split("\t", 1)[1] for row in git.names("ls-files", "-s", "-z") if row.startswith(_GITLINK)]
    changed, new = git.changed("diff-files"), git.names("ls-files", "--others", "--exclude-standard", "-z")
    # A linked worktree has no submodule content, so a folder that holds something was filled by the run.
    nested = [name for name in new if name.endswith("/")] + [name for name in links if os.listdir(wt_path / name)]
    if nested:
        raise LaneCommitRefused("nested_repository", names_text(nested))
    if outside := [name for name in changed if not goes_in(name)]:
        raise LaneCommitRefused("outside_scope", names_text(outside))
    left_out = [name for name in new if not goes_in(name) and not _is_lane_path(name)]
    chosen = changed + [name for name in new if goes_in(name)]
    if not chosen:
        raise LaneCommitRefused("no_changes", f"left out: {names_text(left_out)}" if left_out else "")
    return chosen, left_out


def commit_builder_work(*, inputs: CommitInputs, project_root: Path, wt_path: Path, base_sha: Optional[str],
                        allowed: "Callable[[str], bool]", dispatch_id: str, provider: str, model: str) -> str:
    """Commit the builder's work on *base_sha*; the text names the new files that stayed out, ``""`` for none."""
    if not base_sha:
        raise LaneCommitRefused("base_unknown", "the worktree claim names no base")
    who = {f"GIT_{role}_{part}": value for role in ("AUTHOR", "COMMITTER")
           for part, value in (("NAME", inputs.author), ("EMAIL", inputs.email))}
    clean = {"PATH": os.environ.get("PATH", os.defpath), "GIT_CONFIG_GLOBAL": "/dev/null",
             "GIT_CONFIG_NOSYSTEM": "1", "GIT_WORK_TREE": str(wt_path), **who}
    message = f"{inputs.subject}\n\nProvider: {provider}, model: {model}\n\nDispatch-ID: {dispatch_id}\n"
    try:
        with lane_publication._trusted_bare(project_root) as (bare, hooks, tmp, error):
            if error:
                raise LaneCommitRefused("commit_git_failed", error)
            own = _Git(wt_path, hooks, {**clean, "GIT_DIR": bare["GIT_DIR"], "GIT_INDEX_FILE": f"{tmp}/index",
                                        "GIT_OBJECT_DIRECTORY": inputs.objects})
            checkout = _Git(wt_path, hooks, {**clean, "GIT_DIR": inputs.git_dir})
            head = checkout("rev-parse", "--verify", "HEAD").decode().strip()
            if head != base_sha:
                raise LaneCommitRefused("head_moved", f"HEAD {head[:12]}, base {base_sha[:12]}")
            own("read-tree", head)
            own("update-index", "-q", "--refresh")
            chosen, left_out = _select(own, wt_path, allowed)
            _refuse_filtered(own, chosen)
            hidden = _newly_ignored(own, Path(tmp) / "base")
            own("add", "--pathspec-from-file=-", "--pathspec-file-nul", stdin=_lines(chosen))
            tree = own("write-tree").decode().strip()
            if sorted(own.changed("diff-tree", "-r", head, tree)) != sorted(chosen):
                raise LaneCommitRefused("worktree_changed", "the files changed while the lane was committing")
            new = own("commit-tree", tree, "-p", head, stdin=message.encode("utf-8")).decode().strip()
            checkout("update-ref", "HEAD", new, head)
            try:
                checkout("read-tree", new)
            except BaseException:
                checkout("update-ref", "HEAD", head, new)  # the index still fits the old commit
                raise
    except (OSError, subprocess.SubprocessError) as exc:
        raise LaneCommitRefused("commit_git_failed", type(exc).__name__) from exc
    return "; ".join(f"{why}: {names_text(names)}" for why, names in (
        ("left out, outside the write scope", left_out), ("hidden by an ignore rule of this run", hidden)) if names)
