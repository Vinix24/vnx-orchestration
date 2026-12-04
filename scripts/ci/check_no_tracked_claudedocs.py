#!/usr/bin/env python3
"""CI check: nothing under claudedocs/ may be tracked.

claudedocs/ is the local working directory and is ignored. A path that git
tracks there got in through a force-add; this check refuses it.

Exit 0 when nothing is tracked, 1 when something is, 2 when git fails.
"""
from __future__ import annotations

import subprocess
import sys


def tracked_claudedocs(repo_root: str = ".") -> list[str]:
    result = subprocess.run(
        ["git", "ls-files", "-z", "--", "claudedocs"],
        cwd=repo_root, capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git ls-files failed: {result.stderr.strip()}")
    return [p for p in result.stdout.split("\0") if p]


def main(argv: list[str]) -> int:
    repo_root = argv[1] if len(argv) > 1 else "."
    try:
        tracked = tracked_claudedocs(repo_root)
    except (RuntimeError, OSError) as exc:
        print(f"check_no_tracked_claudedocs: {exc}", file=sys.stderr)
        return 2
    if not tracked:
        print("OK: nothing under claudedocs/ is tracked")
        return 0
    for path in tracked:
        print(f"tracked: {path}")
    print(
        "claudedocs/ is local and ignored. A document meant to be public "
        "belongs in docs/investigations/; otherwise it stays local "
        "(git rm --cached <path>)."
    )
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
