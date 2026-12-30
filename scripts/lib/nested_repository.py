"""Find a repository inside a builder's worktree (OI-3819); the lane does not enter one."""
from __future__ import annotations

import os
from typing import Optional

IGNORE_NESTED = "--ignore-submodules=all"


def find_nested_repository(worktree) -> Optional[str]:
    """The relative path of the first folder below *worktree* that holds ``.git``, else ``None``.

    Starts no process and follows no link. A folder that cannot be listed counts as found and its
    path is returned. A worktree that does not exist holds nothing to enter.
    """
    root = os.fspath(worktree)
    unlisted: "list[str]" = []

    def _unlisted(error: OSError) -> None:
        if not (isinstance(error, FileNotFoundError) and error.filename == root and not os.path.lexists(root)):
            unlisted.append(error.filename or root)

    for folder, directories, files in os.walk(root, onerror=_unlisted, followlinks=False):
        if unlisted:
            break
        # casefold: on a case-insensitive disk git finds ".GIT" when it looks for ".git".
        if folder != root and any(name.casefold() == ".git" for name in (*directories, *files)):
            return os.path.relpath(folder, root)
        directories[:] = sorted(name for name in directories if name.casefold() != ".git")
    return os.path.relpath(unlisted[0], root) if unlisted else None
