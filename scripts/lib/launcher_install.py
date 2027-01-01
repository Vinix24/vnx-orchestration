"""The last step of ``install-central.sh``: the launcher files follow the installed release (ADR-111 decision 3).

Before the migration ``launcher-tree`` names each release at once. After it a release is staged in
``launcher-canary`` for a night, and only ``--replace-canary`` takes the place of a candidate that waits there.

Usage: launcher_install.py [--dry-run] [--replace-canary] <store> <release>

Exit 0: written, staged, already there, or held back by a canary. Exit 1: a fault, with the
reason on one line of stderr; the installer then warns and keeps its own exit code.
"""
from __future__ import annotations

import argparse
import contextlib
import sys
from pathlib import Path
from typing import List, Optional

import launcher_state as ls


def _say(line: str, dry_run: bool) -> None:
    print(f"  [dry-run] {line}" if dry_run else f"[install-central] {line}")


def _warn(line: str) -> None:
    print(f"[install-central] [!] {' '.join(line.split())}", file=sys.stderr)


def _migrated(state) -> bool:
    """Whether new releases go through the canary: a migration promotion that was rolled back later counts too."""
    return any((row["action"], row["kind"]) == ("promote", "migration") and row["phase"] in ls.FINISHED
               for row in state.rows)


def _way_out(canary, migrated: bool) -> str:
    """What ends the wait for ``canary``, for the line that says that it holds a release back."""
    if canary.kind == "migration":
        return "--replace-canary does not replace a migration canary: end it with `vnx launcher cancel` first"
    if not migrated:
        return "--replace-canary does not replace it before the migration"
    return "--replace-canary stages it in the place of the candidate"


def _do(store: Path, held: Optional[ls.Held], state, action: str, release: str, **more: str) -> None:
    """Do ``action``; in a dry run (``held`` is None) only refuse what the real one would refuse."""
    if held is not None:
        ls.write(held, action, tree=release, **more)
        return
    ls._plan(store, action, state, {"tree": release, **more})
    if ls._present(store / "versions" / release):  # a release that is not cloned yet cannot be judged
        ls._check_release(store, release, store / (ls.CANARY if action == "stage" else ls.TREE))


def _follow_state(store: Path, held: Optional[ls.Held], state, release: str, replace: bool) -> None:
    """Stage, install or hold back ``release`` by what the closed ``state`` says."""
    dry_run, migrated, canary = held is None, _migrated(state), state.canary
    if replace and not migrated:
        _say("--replace-canary does nothing before the migration of the launchd jobs", dry_run)
    if state.tree == release:
        _say(f"launcher-tree already names {release}: nothing to stage", dry_run)
    elif canary and canary.tree == release:
        _say(f"launcher-canary already names {release} as the candidate: nothing to stage", dry_run)
    elif canary and not (replace and migrated and canary.kind == "release"):
        _warn(f"launcher-tree stays at {state.tree}: a canary of the kind {canary.kind} runs with {canary.tree}. "
              f"{release} is not staged; {_way_out(canary, migrated)}")
    elif migrated:
        _do(store, held, state, "stage", release, kind="release", **ls.CANARY_PAIR)
        place = f" in the place of {canary.tree}" if canary else ""
        _say(f"{'stage' if dry_run else '[ok] staged'} {release} in launcher-canary{place}: it waits for a night in the "
             f"canary job and then for `vnx launcher promote`; launcher-tree stays at {state.tree}", dry_run)
    else:
        _do(store, held, state, "install", release)
        _say(f"write {release} to {store / ls.TREE} (now {state.tree})" if dry_run
             else f"[ok] launcher-tree names {release} (was {state.tree})", dry_run)


def follow(store: Path, release: str, dry_run: bool, replace: bool = False) -> None:
    """Close an open intent, then let the launcher files follow ``release``. Raises on every fault."""
    with contextlib.nullcontext() if dry_run else ls.locked(store) as held:
        state, closed = ls.preview(store) if dry_run else ls.close_intent(held)
        if closed:
            _say(f"close the {closed['action']} that stopped halfway: {closed['phase']}", dry_run)
        if not state.rows and ls._present(store / ls.RUNS):
            raise ls.LauncherFileInvalid(store / ls.HISTORY, f"holds no line although {ls.RUNS} exists: the history was lost")
        _follow_state(store, held, state, release, replace)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--replace-canary", action="store_true")
    parser.add_argument("store", type=Path)
    parser.add_argument("release")
    args = parser.parse_args(argv)
    try:
        follow(args.store, args.release, args.dry_run, args.replace_canary)
    except (ls.LauncherStateError, OSError) as exc:
        _warn(f"launcher-tree does not follow {args.release}: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
