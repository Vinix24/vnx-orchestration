"""A copy of the checkout to build a wheel from: setuptools writes build/ and *.egg-info beside the source."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def copy_checkout(destination: Path, *patterns: str) -> Path:
    """Copy the files git knows or would add (ignored ones stay behind) to ``destination``."""
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *patterns],
        cwd=REPO_ROOT, check=True, capture_output=True,
    ).stdout
    for name in filter(None, os.fsdecode(listed).split("\0")):
        source, target = REPO_ROOT / name, destination / name
        if not os.path.lexists(source):
            continue  # deleted in the working tree and not yet staged
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target, follow_symlinks=False)
    return destination
