"""The last step of ``install-central.sh``: ``launcher-tree`` follows the installed release (ADR-111 decision 3).

Usage: launcher_install.py [--dry-run] <store> <release>

Exit 0: written, already there, or held back by a canary or by the migration promotion. Exit 1: a fault, with the
reason on one line of stderr; the installer then warns and keeps its own exit code.
"""
from __future__ import annotations

import argparse
import contextlib
import sys
from pathlib import Path
from typing import List, Optional

import launcher_state as ls

RUNS = "state/launcher-canary-runs.ndjson"  # the evidence of the canary (ADR-111 decision 4)


def _say(line: str, dry_run: bool) -> None:
    print(f"  [dry-run] {line}" if dry_run else f"[install-central] {line}")


def _warn(line: str) -> None:
    print(f"[install-central] [!] {' '.join(line.split())}", file=sys.stderr)


def _held_back(state) -> List[str]:
    """Why a release has to go through the canary: a promotion that was rolled back later counts too."""
    found = []
    if any((row["action"], row["kind"]) == ("promote", "migration") and row["phase"] in ls.FINISHED
           for row in state.rows):
        found.append("the history holds a finished promotion of the kind migration")
    if state.canary:
        found.append(f"a canary of the kind {state.canary.kind} runs with {state.canary.tree}")
    return found


def follow(store: Path, release: str, dry_run: bool) -> None:
    """Close an open intent, then write ``launcher-tree`` unless a canary decides. Raises on every fault."""
    with contextlib.nullcontext() if dry_run else ls.locked(store) as held:
        state, closed = ls.preview(store) if dry_run else ls.close_intent(held)
        if closed:
            _say(f"close the {closed['action']} that stopped halfway: {closed['phase']}", dry_run)
        if not state.rows and ls._present(store / RUNS):
            raise ls.LauncherFileInvalid(store / ls.HISTORY, f"holds no line although {RUNS} exists: the history was lost")
        if reasons := _held_back(state):
            _warn(f"launcher-tree stays at {state.tree}: {' and '.join(reasons)}. {release} is not staged")
        elif state.tree == release:
            _say(f"launcher-tree already names {release}", dry_run)
        elif dry_run:
            if ls._present(store / "versions" / release):  # a release that is not cloned yet cannot be judged
                ls._check_release(store, release, store / ls.TREE)
            _say(f"write {release} to {store / ls.TREE} (now {state.tree})", dry_run)
        else:
            done = ls.write(held, "install", tree=release)
            _say(f"[ok] launcher-tree names {release} (was {done['old_tree']})", dry_run)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("store", type=Path)
    parser.add_argument("release")
    args = parser.parse_args(argv)
    try:
        follow(args.store, args.release, args.dry_run)
    except (ls.LauncherStateError, OSError) as exc:
        _warn(f"launcher-tree does not follow {args.release}: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
