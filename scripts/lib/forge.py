#!/usr/bin/env python3
"""The one module that answers about a change (ADR-124, decision 4). Today a change is a GitHub PR.

One function per question. Each starts ``gh`` in the folder of its caller and returns the
``CompletedProcess``, so the caller keeps its own reading of an error: nothing is caught here.

Usage: python3 scripts/lib/forge.py head-branch <number>
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from typing import Any


def _gh_pr(*args: str, **run: Any) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["gh", "pr", *args], capture_output=True, text=True, **run)


def base_and_head(number: Any, fields: str, *, timeout: float) -> subprocess.CompletedProcess[str]:
    """The base branch and the head commit, or the one that ``fields`` names."""
    return _gh_pr("view", str(number), "--json", fields, timeout=timeout)


def files(number: Any, fields: str, *, timeout: float) -> subprocess.CompletedProcess[str]:
    """The files with their counts, and what else ``fields`` asks in the same call."""
    return _gh_pr("view", str(number), "--json", fields, timeout=timeout)


def diff(number: Any, *, timeout: float, check: bool = False) -> subprocess.CompletedProcess[str]:
    """The diff; with ``check`` a failing ``gh`` raises ``CalledProcessError``."""
    return _gh_pr("diff", str(number), timeout=timeout, check=check)


def checks(number: Any, fields: str, *, timeout: float) -> subprocess.CompletedProcess[str]:
    """The checks on the head."""
    return _gh_pr("checks", str(number), "--json", fields, timeout=timeout)


def for_branch(branch: str, *, timeout: float) -> subprocess.CompletedProcess[str]:
    """The changes that have ``branch`` as their head: number and state."""
    return _gh_pr("list", "--head", branch, "--json", "number,state", timeout=timeout)


def head_branch(number: Any) -> subprocess.CompletedProcess[str]:
    """The name of the head branch, as plain text."""
    return _gh_pr("view", str(number), "--json", "headRefName", "--jq", ".headRefName")


def comment(number: Any, body: str) -> subprocess.CompletedProcess[str]:
    """Place a comment on the change."""
    return _gh_pr("comment", str(number), "--body", body)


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
