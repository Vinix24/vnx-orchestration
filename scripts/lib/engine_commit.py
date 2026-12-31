"""The commit an installed package was built from (ADR-045 section 8: ``writer_sha``).

The build writes it into the engine root. A checkout never reads that file: git is its only source.
Standard library only, because the build imports this module too.
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Optional, Tuple

COMMIT_FILE = "BUILD_COMMIT"
_COMMIT = re.compile(r"[0-9a-f]{40}")


def packaged_commit(engine_root: Path) -> str:
    """The commit in the package; ``ValueError`` when the file is not there, unreadable or no commit."""
    path = engine_root / COMMIT_FILE
    try:
        text = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"cannot read the build commit of the package: {exc}") from exc
    if not _COMMIT.fullmatch(text):
        raise ValueError(f"{path} holds no commit of 40 hex digits")
    return text


def source_commit(source: Path) -> Tuple[Optional[str], str]:
    """``(commit, "")`` of a clean checkout at ``source``, else ``(None, why)``; a git tree above it is another's."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}

    def git(*args: str) -> "subprocess.CompletedProcess[str]":
        return subprocess.run(["git", "-C", str(source), *args], capture_output=True, text=True, env=env, check=False)

    try:
        top, head = git("rev-parse", "--show-toplevel"), git("rev-parse", "HEAD")
        changed = git("status", "--porcelain", "--untracked-files=no")
    except OSError as exc:
        return None, f"git does not run: {exc}"
    if top.returncode != 0 or Path(top.stdout.strip()).resolve() != source.resolve():
        return None, f"{source} is not the top of a git work tree"
    if head.returncode != 0 or not _COMMIT.fullmatch(head.stdout.strip()):
        return None, "git names no commit"
    if changed.returncode != 0 or changed.stdout.strip():
        return None, changed.stderr.strip() or "tracked files are changed"
    return head.stdout.strip(), ""
