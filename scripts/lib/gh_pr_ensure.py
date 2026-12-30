"""gh_pr_ensure.py — single shared implementation of "find or create a GitHub PR
for a branch", used by every lane that needs an idempotent auto-PR guarantee.

One call site needs this:
  - pr_enforcement.py (tmux-spawn build-dispatch completion path): opens a PR
    for a worker that committed + pushed its dispatch branch but never ran
    `gh pr create` itself, so T0 does not have to salvage it by hand.

Every call site must share exactly one `gh pr create` invocation — two independent
implementations drift (different flags, different idempotency checks) and that
drift is how duplicate PRs happen.

BILLING SAFETY: No Anthropic SDK. CLI-only (git/gh via subprocess).
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional
from urllib.parse import quote

from gh_failure import RATE_LIMITED, GhRefused, LimitWait, read_failure
from secret_patterns import mask

logger = logging.getLogger(__name__)


def find_open_pr(branch: str, repo_root: Path, *, timeout: int = 20, clock: Callable[[], float] = time.time) -> Optional[int]:
    """The open PR of *branch*, or None when GitHub answered that there is none (one of a fork does not count).

    Raises GhRefused without a clear answer. The colon is encoded too: ``gh`` itself fills in ``:branch`` in a path.
    """
    if not branch:
        return None
    path = f"repos/{{owner}}/{{repo}}/pulls?state=open&head={{owner}}%3A{quote(branch, safe='')}"
    try:
        proc = subprocess.run(["gh", "api", "-i", path], capture_output=True, text=True, timeout=timeout, cwd=str(repo_root))
        if proc.returncode != 0:
            logger.warning("pull request lookup failed for %s: %s", branch, mask(proc.stderr.strip())[:400])
            raise GhRefused(read_failure(proc.returncode, proc.stdout, proc.stderr, cwd=repo_root, clock=clock))
        rows = json.loads(proc.stdout.replace("\r\n", "\n").partition("\n\n")[2])
        if not isinstance(rows, list) or any((row["state"], row["head"]["ref"]) != ("open", branch) for row in rows):
            raise ValueError("not an answer to this question")
        own = [int(row["number"]) for row in rows
               if (row["head"]["repo"] or {}).get("full_name") == row["base"]["repo"]["full_name"]]  # {}: a deleted fork
        return own[0] if own else None
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError) as exc:
        logger.warning("pull request lookup gave no answer for %s: %s", branch, type(exc).__name__)
        raise GhRefused() from exc


class PublicationRefused(Exception):
    """A text of the pull request may not be published; the message is the reason code."""


def create_pr(
    branch: str,
    repo_root: Path,
    *,
    title: str,
    body: str,
    draft: bool = False,
    timeout: int = 60,
    clock: Callable[[], float] = time.time,
) -> Optional[int]:
    """Create a GitHub PR for *branch*; return the PR number, or None on failure.

    Raises PublicationRefused before any call when a text holds a secret or a private name.
    Raises GhRefused for a rate limit; `gh` unavailability / auth / network errors are reported via the
    None return, not propagated — a transient GitHub outage must not crash a
    dispatch lane.
    """
    from publication_guard import origin_push_url, text_refusal  # here: lane_publication imports this module
    refused, _detail = text_refusal(
        (("pr_title", title), ("pr_body", body), ("branch_name", branch)), origin_push_url(repo_root))
    if refused:
        raise PublicationRefused(refused)
    cmd = ["gh", "pr", "create", "--title", title, "--body", body, "--head", branch]
    if draft:
        cmd.append("--draft")
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout,
            cwd=str(repo_root),
        )
        if proc.returncode != 0:
            logger.warning("gh pr create failed for %s: %s", branch, mask((proc.stderr or "").strip())[:400])
            failure = read_failure(proc.returncode, proc.stdout, proc.stderr, cwd=repo_root, clock=clock)
            if failure.code == RATE_LIMITED:
                raise GhRefused(failure)
            return None
        url = proc.stdout.strip()
        m = re.search(r"/pull/(\d+)", url)
        if m:
            return int(m.group(1))
        logger.warning("Could not parse PR number from gh output for %s: %s", branch, url[:200])
        return None
    except Exception as exc:  # noqa: BLE001
        if isinstance(exc, GhRefused):
            raise
        logger.warning("create_pr exception for %s: %s", branch, mask(str(exc)))
        return None


def ensure_pr(
    branch: str,
    repo_root: Path,
    *,
    title: str,
    body: str,
    draft: bool = False,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    """Idempotently ensure an open PR exists for *branch*.

    Re-checks for an open PR immediately before creating one and again treats a
    "gh pr create" failure that reports the PR already exists as success (a race
    between the initial lookup and the create call), so concurrent callers never
    produce two PRs for the same branch.

    Returns {"pr_number": int|None, "created": bool, "reason": str|None}.
    "reason" is populated only when pr_number is None (a genuine failure).
    It starts with ``rate_limited`` or ``failed`` when GitHub gave no answer; after such a lookup no PR is created.
    It is the reason code of ``publication_guard`` when a text of the PR may not be published.
    """
    wait = LimitWait(f"pull request of {branch}", clock=clock, sleep=sleep)
    pr_number, refused = wait.run(lambda: find_open_pr(branch, repo_root, clock=clock))
    if pr_number is not None or refused:
        return {"pr_number": pr_number, "created": False, "reason": refused}

    try:
        pr_number, refused = wait.run(lambda: create_pr(branch, repo_root, title=title, body=body, draft=draft, clock=clock))
    except PublicationRefused as exc:
        return {"pr_number": None, "created": False, "reason": str(exc)}
    if pr_number is not None:
        return {"pr_number": pr_number, "created": True, "reason": None}

    # create_pr failed — re-check once for a PR that appeared concurrently (a
    # racing caller, or `gh pr create` itself failing only because one already
    # exists) before reporting a genuine failure.
    pr_number, unknown = wait.run(lambda: find_open_pr(branch, repo_root, clock=clock))
    if pr_number is not None:
        return {"pr_number": pr_number, "created": False, "reason": None}

    return {
        "pr_number": None,
        "created": False,
        "reason": refused or unknown or f"gh pr create failed for branch {branch!r} (no open PR found on retry)",
    }
