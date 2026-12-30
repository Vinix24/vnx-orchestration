"""Client hooks that leave a marker, at the places every linked worktree reads (OI-3817)."""
from __future__ import annotations

import subprocess
from pathlib import Path

HOOK_PLACES = ("shared_git_hooks", "absolute_hooks_path")


def install_marker_hooks(main: Path, root: Path, place: str) -> Path:
    """Install the hooks for the checkout *main*; return the file they write to."""
    hooks = main / ".git" / "hooks" if place == "shared_git_hooks" else root / "absolute-hooks"
    hooks.mkdir(exist_ok=True)
    marker = root / "hooks-ran"
    for name in ("pre-commit", "prepare-commit-msg", "post-commit", "pre-push"):
        hook = hooks / name
        hook.write_text(f"#!/bin/sh\necho {name} >> '{marker}'\n")
        hook.chmod(0o755)
    subprocess.run(["git", "-C", str(main), "config", "core.hooksPath", str(hooks)], check=True)
    return marker
