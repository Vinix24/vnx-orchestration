#!/usr/bin/env python3
"""vnx update-main: fast-forward the main checkout, after the review seats that read it (OI-1900).

Exit 0 updated or up to date, 1 refused, 2 usage, 3 the wait limit passed; 1 and 3 change nothing.
With --check: 0 no seat reads, 1 a seat reads or it cannot be told.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))

import main_checkout_lock as lock  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if done.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed in {repo}: {done.stderr.strip()}")
    return done.stdout.strip()


def _plan(main: Path, branch: str) -> tuple[str, str]:
    if (current := _git(main, "rev-parse", "--abbrev-ref", "HEAD")) != branch:
        raise RuntimeError(f"{main} is on {current}, not on {branch}")
    if _git(main, "status", "--porcelain", "--untracked-files=no"):
        raise RuntimeError(f"{main} has tracked changes")
    head, target = _git(main, "rev-parse", "HEAD", f"refs/remotes/origin/{branch}").split()
    base = _git(main, "merge-base", head, target)
    if base not in (head, target):
        raise RuntimeError(f"{branch} and origin/{branch} went apart, a fast-forward is not possible")
    return head, head if base == target else target


def update(main: Path, wait_s: float) -> str:
    branch = _git(main, "symbolic-ref", "--short", "refs/remotes/origin/HEAD").partition("/")[2]
    _plan(main, branch)  # refuse before the network and the wait
    _git(main, "fetch", "origin", branch)
    head, target = _plan(main, branch)
    if head == target:
        return f"{branch} is up to date at {head[:12]}"
    if lock.seat_reads(main):
        print(f"update-main: a review seat reads {main}, waiting at most {wait_s:g} s", file=sys.stderr, flush=True)
    with lock.updating(main, wait_s):
        head, target = _plan(main, branch)  # again: the wait can be long
        _git(main, "merge", "--ff-only", "--no-autostash", target)
    return f"{branch}: {head[:12]} -> {target[:12]}"


def main() -> int:
    parser = argparse.ArgumentParser(prog="vnx update-main", description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--repo", type=Path, default=".", help="any checkout of the project")
    parser.add_argument("--timeout", type=float, default=lock.UPDATER_WAIT_S, help="seconds to wait (default %(default)g)")
    parser.add_argument("--check", action="store_true", help="only say whether a seat reads now: exit 1, else 0")
    args = parser.parse_args()
    if not 0 <= args.timeout < float("inf"):  # refuses NaN too: that limit would never pass
        parser.error(f"invalid --timeout {args.timeout}")
    try:
        checkout = Path(_git(args.repo, "worktree", "list", "--porcelain").splitlines()[0].partition(" ")[2])
        if args.check:
            reads = lock.seat_reads(checkout)
            print(f"{'a' if reads else 'no'} review seat reads {checkout}")
            return int(reads)
        print(update(checkout, args.timeout))
        return 0
    except (RuntimeError, OSError) as exc:
        print(f"update-main: nothing changed: {exc}", file=sys.stderr)
        return 3 if isinstance(exc, lock.LockWaitExpired) else 1


if __name__ == "__main__":
    sys.exit(main())
