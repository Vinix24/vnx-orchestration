#!/usr/bin/env python3
"""The one module that answers about a change (ADR-124, decision 4). Today a change is a GitHub PR.

One function per question. Each starts ``gh`` in the folder of its caller and returns the
``CompletedProcess``, so the caller keeps its own reading of an error: nothing is caught here.

A caller with a start of its own passes it as ``run``. It gets the arguments after ``gh``, and the
keywords of the call when there are any; what it returns is the answer.

Usage: python3 scripts/lib/forge.py head-branch <number>
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from typing import Any, Callable, Optional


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
