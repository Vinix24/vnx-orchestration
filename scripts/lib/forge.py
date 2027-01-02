#!/usr/bin/env python3
"""The one module that answers about a change (ADR-124, decision 4). Today a change is a GitHub PR.

One function per question. Each starts ``gh`` in the folder of its caller and returns the
``CompletedProcess``, so the caller keeps its own reading of an error: nothing is caught here.

A caller with a start of its own passes it as ``run``. It gets the arguments after ``gh``, and the
keywords of the call when there are any; what it returns is the answer.

``move_protected_branch`` is the exception: it starts ``git`` in a local repository and raises when it refuses.

Usage: python3 scripts/lib/forge.py head-branch <number>
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tempfile
from typing import Any, Callable, Optional
from urllib.parse import quote


def _gh_pr(*args: str, **run: Any) -> subprocess.CompletedProcess[str]:
    return _gh(["pr", *args], None, run)


def _gh(args: list[str], run: Optional[Callable[..., Any]], start: dict[str, Any]) -> Any:
    if run is not None:
        return run(args, **start)
    return subprocess.run(["gh", *args], capture_output=True, text=True, **start)


def base_and_head(number: Any, fields: str, *, timeout: float) -> subprocess.CompletedProcess[str]:
    """The base branch and the head commit, or the one that ``fields`` names."""
    return _gh_pr("view", str(number), "--json", fields, timeout=timeout)


def files(number: Any, fields: str, *, timeout: float) -> subprocess.CompletedProcess[str]:
    """The files with their counts, and what else ``fields`` asks in the same call."""
    return _gh_pr("view", str(number), "--json", fields, timeout=timeout)


def diff(number: Any, *, timeout: float, **check: bool) -> subprocess.CompletedProcess[str]:
    """The diff; with ``check=True`` a failing ``gh`` raises ``CalledProcessError``."""
    return _gh_pr("diff", str(number), timeout=timeout, **check)


def checks(number: Any, fields: str, *, timeout: float) -> subprocess.CompletedProcess[str]:
    """The checks on the head."""
    return _gh_pr("checks", str(number), "--json", fields, timeout=timeout)


def for_branch(branch: str, *, timeout: float) -> subprocess.CompletedProcess[str]:
    """The changes that have ``branch`` as their head: number and state."""
    return _gh_pr("list", "--head", branch, "--json", "number,state", timeout=timeout)


def head_branch(number: Any) -> subprocess.CompletedProcess[str]:
    """The name of the head branch, as plain text."""
    return _gh_pr("view", str(number), "--json", "headRefName", "--jq", ".headRefName")


def change(number: Any, fields: str, *, repo: Optional[str] = None, run: Optional[Callable[..., Any]] = None,
           **start: Any) -> Any:
    """The ``fields`` of one change in ``repo``; an empty name goes to ``gh`` too, never to the folder instead."""
    named = [] if repo is None else ["--repo", repo]
    return _gh(["pr", "view", str(number), *named, "--json", fields], run, start)


def of_branch(branch: str, fields: str, *, run: Optional[Callable[..., Any]] = None, **start: Any) -> Any:
    """The changes of every state that have ``branch`` as their head."""
    return _gh(["pr", "list", "--head", branch, "--state", "all", "--json", fields], run, start)


def in_state(state: str, fields: str, limit: str, *, run: Optional[Callable[..., Any]] = None, **start: Any) -> Any:
    """At most ``limit`` changes in one state."""
    return _gh(["pr", "list", "--state", state, "--json", fields, "--limit", limit], run, start)


def newest_of_branch(branch: str, fields: str, limit: str, *, run: Optional[Callable[..., Any]] = None,
                     **start: Any) -> Any:
    """At most ``limit`` changes of every state that have ``branch`` as their head, the newest first."""
    return _gh(["pr", "list", "--state", "all", "--head", branch, "--json", fields, "--limit", limit], run, start)


def all_of_branch(branch: str, fields: str, *, repo: Optional[str] = None, run: Optional[Callable[..., Any]] = None,
                  **start: Any) -> Any:
    """As ``of_branch``, in ``repo``; an empty name goes to ``gh`` too, as in ``change``."""
    named = [] if repo is None else ["--repo", repo]
    return _gh(["pr", "list", *named, "--state", "all", "--head", branch, "--json", fields], run, start)


def first_in_state(state: str, limit: str, fields: str, *, run: Optional[Callable[..., Any]] = None, **start: Any) -> Any:
    """As ``in_state``, for the callers that name the limit before the fields."""
    return _gh(["pr", "list", "--state", state, "--limit", limit, "--json", fields], run, start)


def state_of(number: Any, *, run: Optional[Callable[..., Any]] = None, **start: Any) -> Any:
    """The state of the change, as plain text."""
    return _gh(["pr", "view", str(number), "--json", "state", "--jq", ".state"], run, start)


def open_of_branch(branch: str, *, run: Optional[Callable[..., Any]] = None, **start: Any) -> Any:
    """The open changes of ``branch`` in this repository, after the status line and the headers of the answer.

    The colon is encoded too: ``gh`` itself fills in ``:branch`` in a path.
    """
    path = f"repos/{{owner}}/{{repo}}/pulls?state=open&head={{owner}}%3A{quote(branch, safe='')}"
    return _gh(["api", "-i", path], run, start)


def changes_with_commit(sha: str, *, repo: str, run: Optional[Callable[..., Any]] = None, **start: Any) -> Any:
    """The changes in ``repo`` that contain a commit, at most 100."""
    return _gh(["api", f"repos/{repo}/commits/{sha}/pulls?per_page=100"], run, start)


def open_change(branch: str, *, title: str, body: str, draft: bool, run: Optional[Callable[..., Any]] = None,
                **start: Any) -> Any:
    """Open a change for ``branch``. The caller checks the texts with ``publication_guard.text_refusal`` first."""
    args = ["pr", "create", "--title", title, "--body", body, "--head", branch]
    return _gh([*args, "--draft"] if draft else args, run, start)


def comment_on_change(number: Any, text: str, *, run: Optional[Callable[..., Any]] = None, **start: Any) -> Any:
    """Put ``text`` on the change. The caller checks it with ``publication_guard.text_refusal`` first."""
    return _gh(["pr", "comment", str(number), "--body", text], run, start)


def close_change(number: Any, comment: str, *, repo: str, run: Optional[Callable[..., Any]] = None, **start: Any) -> Any:
    """Close the change in ``repo``, with ``comment`` unless it is "". The caller checks that text, as above."""
    return _gh(["pr", "close", str(number), "--repo", repo, *(["--comment", comment] if comment else [])], run, start)


def auto_merge_allowed(*, run: Optional[Callable[..., Any]] = None, **start: Any) -> Any:
    """Whether the repository allows auto-merge: ``true`` or ``false`` as plain text."""
    return _gh(["api", "repos/{owner}/{repo}", "--jq", ".allow_auto_merge"], run, start)


def merge(number: Any, method: str, *, head: str, auto: bool, run: Optional[Callable[..., Any]] = None,
          **start: Any) -> Any:
    """Merge the change, pinned to ``head``; an empty ``head`` merges without the pin."""
    args = ["pr", "merge", str(number), f"--{method}"]
    if head:
        args += ["--match-head-commit", head]
    if auto:
        args += ["--auto"]
    return _gh(args, run, start)


def check_runs(sha: str, attempts: str, *, run: Optional[Callable[..., Any]] = None, **start: Any) -> Any:
    """The check runs on a commit, every page; ``attempts`` is ``latest`` or ``all``."""
    return _gh(["api", f"repos/{{owner}}/{{repo}}/commits/{sha}/check-runs?per_page=100&filter={attempts}",
                "--paginate", "--slurp"], run, start)


def commit_statuses(sha: str, *, run: Optional[Callable[..., Any]] = None, **start: Any) -> Any:
    """The commit statuses on a commit."""
    return _gh(["api", f"repos/{{owner}}/{{repo}}/commits/{sha}/status?per_page=100"], run, start)


def workflow_runs(sha: str, *, run: Optional[Callable[..., Any]] = None, **start: Any) -> Any:
    """The runs of every workflow on a commit."""
    return _gh(["api", f"repos/{{owner}}/{{repo}}/actions/runs?head_sha={sha}&per_page=100"], run, start)


def run_jobs(run_id: Any, *, run: Optional[Callable[..., Any]] = None, **start: Any) -> Any:
    """The jobs of one run."""
    return _gh(["api", f"repos/{{owner}}/{{repo}}/actions/runs/{run_id}/jobs?per_page=100"], run, start)


def runs_on_commit(sha: str, workflow: str, limit: str, fields: str, *,
                   run: Optional[Callable[..., Any]] = None, **start: Any) -> Any:
    """At most ``limit`` runs of one workflow on a commit, on whatever branch."""
    return _gh(["run", "list", "--commit", sha, "--workflow", workflow, "--limit", limit, "--json", fields], run, start)


def runs_on_branch(branch: str, workflow: str, limit: str, fields: str, *, event: Optional[str] = None,
                   run: Optional[Callable[..., Any]] = None, **start: Any) -> Any:
    """At most ``limit`` runs of one workflow on a branch; ``event`` names what started them."""
    return _gh(["run", "list", "--branch", branch, "--workflow", workflow, *([] if event is None else ["--event", event]),
                "--limit", limit, "--json", fields], run, start)


def failed_runs(branch: str, limit: str, fields: str, *, run: Optional[Callable[..., Any]] = None,
                **start: Any) -> Any:
    """At most ``limit`` failed runs of every workflow on a branch."""
    return _gh(["run", "list", "--branch", branch, "--status", "failure", "--limit", limit, "--json", fields], run, start)


def failed_log(run_id: str, *, run: Optional[Callable[..., Any]] = None, **start: Any) -> Any:
    """The log of the failed steps of one run, as plain text."""
    return _gh(["run", "view", run_id, "--log-failed"], run, start)


def commits(branch: str, limit: int, *, run: Optional[Callable[..., Any]] = None, **start: Any) -> Any:
    """The newest commits of a branch: sha, tab and committer date per line."""
    return _gh(["api", f"repos/{{owner}}/{{repo}}/commits?sha={branch}&per_page={limit}",
                "--jq", ".[] | [.sha, .commit.committer.date] | @tsv"], run, start)


def commit_files(sha: str, *, run: Optional[Callable[..., Any]] = None, **start: Any) -> Any:
    """The names of the files of a commit, one per line."""
    return _gh(["api", f"repos/{{owner}}/{{repo}}/commits/{sha}", "--jq", ".files[].filename"], run, start)


def commit_at(ref: str, *, run: Optional[Callable[..., Any]] = None, **start: Any) -> Any:
    """The sha of the commit that ``ref`` names."""
    return _gh(["api", f"repos/{{owner}}/{{repo}}/commits/{quote(ref, safe='/')}", "--jq", ".sha"], run, start)


def commit(sha: str, *, repo: str, run: Optional[Callable[..., Any]] = None, **start: Any) -> Any:
    """One commit in ``repo``, whole."""
    return _gh(["api", f"repos/{repo}/commits/{sha}"], run, start)


def branch(name: str, *, repo: str, run: Optional[Callable[..., Any]] = None, **start: Any) -> Any:
    """One branch in ``repo``; ``gh`` says 404 when it is not there."""
    return _gh(["api", f"repos/{repo}/branches/{name}"], run, start)


def branches_under(prefix: str, *, repo: str, run: Optional[Callable[..., Any]] = None, **start: Any) -> Any:
    """The refs in ``repo`` of the branches that begin with ``prefix``, every page."""
    return _gh(["api", "--paginate", "--slurp", f"repos/{repo}/git/matching-refs/heads/{prefix}"], run, start)


def contents_at(path: str, ref: str, *, run: Optional[Callable[..., Any]] = None, **start: Any) -> Any:
    """A file, or the listing of a folder, at ``ref``."""
    return _gh(["api", f"repos/{{owner}}/{{repo}}/contents/{path}?ref={quote(ref, safe='')}"], run, start)


def files_with_status(number: Any, *, run: Optional[Callable[..., Any]] = None, **start: Any) -> Any:
    """The files of a change with their status and old name, every page."""
    return _gh(["api", f"repos/{{owner}}/{{repo}}/pulls/{number}/files", "--paginate", "--slurp"], run, start)


def repository_name(*, run: Optional[Callable[..., Any]] = None, **start: Any) -> Any:
    """``owner/name`` of the repository, as plain text."""
    return _gh(["repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"], run, start)


def repository(*, run: Optional[Callable[..., Any]] = None, **start: Any) -> Any:
    """The repository with its settings."""
    return _gh(["api", "repos/{owner}/{repo}"], run, start)


def rulesets(*, run: Optional[Callable[..., Any]] = None, **start: Any) -> Any:
    """The rulesets of the repository."""
    return _gh(["api", "repos/{owner}/{repo}/rulesets"], run, start)


def branch_protection(branch: str, *, run: Optional[Callable[..., Any]] = None, **start: Any) -> Any:
    """The protection of a branch."""
    return _gh(["api", f"repos/{{owner}}/{{repo}}/branches/{branch}/protection"], run, start)


def merge_queue(branch: str, query: str, *, run: Optional[Callable[..., Any]] = None, **start: Any) -> Any:
    """The answer to the GraphQL ``query`` about the merge queue of a branch."""
    return _gh(["api", "graphql", "-F", "owner={owner}", "-F", "name={repo}",
                "-f", f"branch={branch}", "-f", f"query={query}"], run, start)


def move_protected_branch(repository: Any, branch: str, new: str, old: str) -> None:
    """Move ``branch`` from ``old`` to ``new``, or raise ``LocalOriginError``; a first value has the zero id as ``old``.

    This way around the hook is no secret: the hook is no lock, and the ledger line makes a move right (ADR-124, 1).

    The error is the one of the module used here: ``local_origin`` when that name can be imported, else
    ``scripts.lib.local_origin``. With both ``scripts/lib`` and the repository root on the path, one process can load
    both names and then has two classes: catching ``scripts.lib.local_origin.LocalOriginError`` misses the one raised.
    """
    try:  # imported here, so that the questions about a change do not load it
        import local_origin
    except ModuleNotFoundError as exc:  # loaded as scripts.lib.forge, without scripts/lib on the path
        if exc.name != "local_origin":
            raise
        from scripts.lib import local_origin

    local_origin.common_folder(repository)
    local_origin.check_branch_name(branch)
    size = {"sha1": 40, "sha256": 64}.get(local_origin.git(repository, "rev-parse", "--show-object-format").stdout.strip(), 0)
    for name, value in (("new", new), ("old", old)):
        if not size or not re.fullmatch(f"[0-9a-f]{{{size}}}", value):
            raise local_origin.LocalOriginError(f"{name} is not a full commit id of this repository: {value!r}")
    if local_origin.git(repository, "--no-replace-objects", "cat-file", "-t", new).stdout.strip() != "commit":
        raise local_origin.LocalOriginError(f"new is not a commit: {new}")
    with tempfile.TemporaryDirectory(prefix="vnx-no-hooks-") as empty:
        local_origin.git(repository, "-c", f"core.hooksPath={empty}", "update-ref", f"refs/heads/{branch}", new, old)


def main() -> int:
    parser = argparse.ArgumentParser(prog="forge.py", description="Ask about a change.")
    parser.add_argument("question", choices=("head-branch",))
    parser.add_argument("number")
    answer = head_branch(parser.parse_args().number)
    sys.stdout.write(answer.stdout)
    sys.stderr.write(answer.stderr)
    return answer.returncode


if __name__ == "__main__":
    sys.exit(main())
