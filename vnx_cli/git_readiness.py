"""Can a dispatch start in this folder? One answer for dispatch-agent, init and doctor (F9).

Only reads: git gets five seconds per call, never fetches and never writes.
"""

import os
import subprocess
from pathlib import Path
from typing import NamedTuple, Optional

OK = "ok"
NO_WORK_TREE = "no_work_tree"
NO_COMMIT = "no_commit"
NO_ORIGIN = "no_origin"
BASE_UNRESOLVED = "base_unresolved"
UNMEASURED = "unmeasured"

_TIMEOUT_SECONDS = 5


class GitReadiness(NamedTuple):
    reason: str
    headline: str
    commands: "tuple[str, ...]" = ()
    warning: str = ""  # set when the commands add files; it must be read before the first one

    @property
    def text(self) -> str:
        head = f"{self.headline} {self.warning}".rstrip()
        return "\n".join([head, *(f"  {command}" for command in self.commands)])

    @property
    def one_line(self) -> str:
        if self.warning:  # never a pasteable chain from `git add -A` to a push
            return f"{self.headline} `vnx dispatch-agent` prints the commands."
        joiner = "  or  " if self.reason == BASE_UNRESOLVED else " && "
        return f"{self.headline} {joiner.join(self.commands)}".rstrip()


def _git(folder: Path, *args: str) -> "Optional[subprocess.CompletedProcess]":
    """None when git is missing or does not answer in time."""
    env = {**os.environ, "LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"}
    try:
        return subprocess.run(
            ["git", "-C", str(folder), *args], capture_output=True, text=True, env=env,
            stdin=subprocess.DEVNULL, timeout=_TIMEOUT_SECONDS, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _resolves(folder: Path, ref: str) -> Optional[bool]:
    probe = _git(folder, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}")
    return None if probe is None else probe.returncode == 0


def _unmeasured(folder: Path) -> GitReadiness:
    return GitReadiness(UNMEASURED, f"could not measure git in {folder} (git is missing or does not answer)")


def _advice(reason: str, folder: Path, base_ref: Optional[str]) -> GitReadiness:
    base = base_ref or "origin/main"
    branch = base[len("origin/"):] if base.startswith("origin/") else "main"
    commit = ('git add -A', 'git commit -m "first commit"')
    publish = ("git remote add origin <url of your GitHub repository>", f"git push -u origin HEAD:{branch}")
    create = "Create an empty repository on GitHub, then run in that folder:"
    private = ("Put everything that must stay private, such as .env, in .gitignore first: `git add -A` takes "
               "every other file. Create an empty private repository on GitHub, then run in that folder:")
    if reason == NO_WORK_TREE:
        return GitReadiness(reason, f"{folder} is in no git work tree.",
                            ("git init -b main", *commit, *publish), private)
    if reason == NO_COMMIT:
        return GitReadiness(reason, f"The repository in {folder} has no commit.", (*commit, *publish), private)
    if reason == NO_ORIGIN:
        return GitReadiness(reason, f"The repository in {folder} has no remote 'origin', and the base is "
                                    f"{base}. {create}", publish)
    fetch = f"git fetch origin {branch}" if base.startswith("origin/") else "git fetch origin"
    return GitReadiness(reason, f"Base ref {base!r} does not resolve in {folder}. Push it if it is only "
                                "local, fetch it if it is only on GitHub (or pass another --base-ref):",
                        (f"git push -u origin HEAD:{branch}", fetch))


def check_git(folder: Path, base_ref: Optional[str] = None, work_ref: Optional[str] = None) -> GitReadiness:
    """Without ``base_ref`` only the presence of a repository is checked.

    A missing ``origin/`` base that the remote has is OK: the door fetches it. A local
    ``work_ref`` that resolves needs no ``origin``.
    """
    probe = _git(folder, "rev-parse", "--git-dir")
    if probe is None:
        return _unmeasured(folder)
    if probe.returncode != 0:
        if "not a git repository" in probe.stderr:
            return _advice(NO_WORK_TREE, folder, base_ref)
        return _unmeasured(folder)
    top = _git(folder, "rev-parse", "--show-toplevel")
    ready = GitReadiness(OK, (top.stdout.strip() if top and top.returncode == 0 else "") or str(folder))
    if base_ref is None:
        return ready
    found = _resolves(folder, base_ref)
    if found is None:
        return _unmeasured(folder)
    if found or (work_ref and not work_ref.startswith("origin/") and _resolves(folder, work_ref)):
        return ready
    remote = _git(folder, "remote", "get-url", "origin") if base_ref.startswith("origin/") else None
    if base_ref.startswith("origin/"):
        if remote is None:
            return _unmeasured(folder)
        if remote.returncode == 0:
            heads = _git(folder, "ls-remote", "--exit-code", "--heads", "origin",
                         f"refs/heads/{base_ref[len('origin/'):]}")
            if heads is None or heads.returncode not in (0, 2):
                return _unmeasured(folder)
            if heads.returncode == 0:
                return ready
    commits = _git(folder, "rev-list", "-n", "1", "--all")
    if commits is None or commits.returncode != 0:
        return _unmeasured(folder)
    if not commits.stdout.strip():
        return _advice(NO_COMMIT, folder, base_ref)
    if remote is not None and remote.returncode != 0:
        return _advice(NO_ORIGIN, folder, base_ref)
    return _advice(BASE_UNRESOLVED, folder, base_ref)
