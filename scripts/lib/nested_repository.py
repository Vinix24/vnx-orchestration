"""Find a repository inside a builder's worktree (OI-3819); the lane does not enter one."""
from __future__ import annotations

import os
import sys
from typing import Optional

# Not "all": that would also hide a staged change of the link itself.
IGNORE_NESTED = "--ignore-submodules=dirty"


def find_nested_repository(worktree) -> Optional[str]:
    """The relative path of the first folder below *worktree* that holds ``.git``, else ``None``.

    No process, no links followed. An unlistable folder counts as found; an absent worktree does not."""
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


def _main(argv: "list[str]") -> int:
    """Print the path and return 1; return 0 when there is none, 2 when it could not look."""
    try:
        (worktree,) = argv
        if not os.path.isdir(worktree):
            raise NotADirectoryError(f"not a directory: {worktree!r}")
        nested = find_nested_repository(worktree)
        if nested is None:
            return 0
        sys.stdout.buffer.write(os.fsencode(nested) + b"\n")
    except Exception as error:
        print(f"nested_repository: could not look: {error}", file=sys.stderr)
        return 2
    return 1


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
