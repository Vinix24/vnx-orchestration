#!/usr/bin/env python3
"""Make what VNX copied out of a read-only release writable for its owner.

rsync, cp and copytree take the mode of the source along, so a copy of an installed
release is read-only and git cannot replace a file in it. Only paths with a
counterpart in the shipped tree get ``u+w``; no symlink is followed.
"""

from __future__ import annotations

import argparse
import os
import stat
import sys
from pathlib import Path
from typing import Iterator, Tuple


def _read_only(shipped: Path, dest: Path) -> Iterator[Tuple[Path, int]]:
    """Yield (path, mode) for each copy under *dest* that its owner cannot write."""
    pending = [Path()]
    while pending:
        relative = pending.pop()
        path = dest / relative
        try:
            mode = os.lstat(path).st_mode
        except (FileNotFoundError, NotADirectoryError):
            continue
        if stat.S_ISLNK(mode):
            continue
        if not mode & stat.S_IWUSR:
            yield path, mode
        source = shipped / relative
        if stat.S_ISDIR(mode) and source.is_dir():
            pending.extend(relative / name for name in os.listdir(source))


def make_writable(shipped: Path, dest: Path) -> None:
    """Add ``u+w`` to each copy of *shipped* (a tree or one file) at *dest*."""
    for path, mode in _read_only(shipped, dest):
        os.chmod(path, stat.S_IMODE(mode) | stat.S_IWUSR)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", action="store_true", help="report only, change nothing")
    parser.add_argument("shipped", type=Path)
    parser.add_argument("dest", type=Path, nargs="+")
    args = parser.parse_args()
    try:
        if not args.count:
            for dest in args.dest:
                make_writable(args.shipped, dest)
            return 0
        modes = [mode for dest in args.dest for _, mode in _read_only(args.shipped, dest)]
    except OSError as exc:
        print(f"ERROR: cannot make the copies of {args.shipped} writable: {exc}", file=sys.stderr)
        return 1
    if modes:
        folders = sum(1 for mode in modes if stat.S_ISDIR(mode))
        print(f"[skills-sync] {folders} folder(s) and {len(modes) - folders} file(s) are not "
              "writable; --apply makes them writable")
    return 0


if __name__ == "__main__":
    sys.exit(main())
