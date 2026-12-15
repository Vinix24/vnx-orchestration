#!/usr/bin/env python3
"""Link the T0 skills into the codex skills dir from their sources.

``sync`` makes ``$CODEX_HOME/skills/<name>`` an absolute symlink to the skill's
source dir; a plain directory or file in that place is moved to
``$CODEX_HOME/skills-backup-<UTC timestamp>/`` first. ``check`` prints one state
per skill and exits 0 only when all of them are ``current``.
"""
from __future__ import annotations

import argparse
import fcntl
import os
import shutil
import stat
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Mapping

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))

from project_root import resolve_project_root

T0_SKILLS = (
    "t0-orchestrator",
    "planner",
    "fabric-reference",
    "horizon",
    "panel",
    "kickoff",
    "rotate",
    "build-log",
    "daily-log",
    "goal-prompting",
)

CURRENT = "current"
MISSING = "missing"
STALE_COPY = "stale-copy"
WRONG_TARGET = "wrong-target"
DANGLING = "dangling"
MISSING_SOURCE = "missing-source"


class SyncRefused(Exception):
    """A target is in a shape that sync must not change."""


def _home_dir(env: Mapping[str, str], override: str, default: str) -> Path:
    value = env.get(override)
    if value:
        return Path(os.path.abspath(value))
    home = env.get("HOME")
    if not home:
        raise SyncRefused(f"neither {override} nor HOME is set")
    return Path(os.path.abspath(home)) / default


def _is_skill_dir(path: Path) -> bool:
    # Only "not there" means absent; a permission or I/O error propagates.
    try:
        return stat.S_ISREG(os.stat(path / "SKILL.md").st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False


def find_source(name: str, roots: tuple[Path, ...]) -> Path | None:
    for root in roots:
        candidate = root / name
        if _is_skill_dir(candidate):
            return Path(os.path.abspath(candidate))
    return None


def classify(target: Path, source: Path | None) -> str:
    if source is None:
        return MISSING_SOURCE
    try:
        mode = os.lstat(target).st_mode
    except FileNotFoundError:
        return MISSING
    if not stat.S_ISLNK(mode):
        return STALE_COPY
    try:
        linked = os.stat(target)
    except (FileNotFoundError, NotADirectoryError):
        return DANGLING
    return CURRENT if os.path.samestat(linked, os.stat(source)) else WRONG_TARGET


@contextmanager
def _sync_lock(codex_home: Path) -> Iterator[None]:
    codex_home.mkdir(parents=True, exist_ok=True)
    with open(codex_home / ".skills-sync.lock", "a") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield


class _Backup:
    """One backup dir per sync run, created on first use and never reused."""

    def __init__(self, codex_home: Path) -> None:
        self._codex_home = codex_home
        self._dir: Path | None = None

    def directory(self) -> Path:
        if self._dir is None:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            base = f"skills-backup-{stamp}"
            candidate, n = self._codex_home / base, 1
            while True:
                try:
                    candidate.mkdir()
                    break
                except FileExistsError:
                    n += 1
                    candidate = self._codex_home / f"{base}-{n}"
            self._dir = candidate
        return self._dir


def _move_to_backup(target: Path, source: Path, backup: _Backup) -> Path:
    if os.path.samefile(target, source):
        raise SyncRefused(f"{target} is the source dir itself; nothing moved")
    destination = backup.directory() / target.name
    shutil.move(str(target), str(destination))
    return destination


def _link(target: Path, source: Path, state: str, backup: _Backup) -> str:
    tmp = target.with_name(f"{target.name}.tmp-{os.getpid()}")
    os.symlink(source, tmp, target_is_directory=True)
    moved: Path | None = None
    try:
        if state == STALE_COPY:
            moved = _move_to_backup(target, source, backup)
        os.replace(tmp, target)
    except BaseException:
        os.unlink(tmp)
        if moved is not None and not os.path.lexists(target):
            shutil.move(str(moved), str(target))
        raise
    suffix = f" (previous entry in {moved})" if moved else ""
    return f"linked -> {source}{suffix}"


def sync(codex_home: Path, roots: tuple[Path, ...]) -> int:
    skills_dir = codex_home / "skills"
    failures = 0
    with _sync_lock(codex_home):
        skills_dir.mkdir(exist_ok=True)
        backup = _Backup(codex_home)
        for name in T0_SKILLS:
            target = skills_dir / name
            try:
                source = find_source(name, roots)
                state = classify(target, source)
                if state == MISSING_SOURCE:
                    failures += 1
                    print(f"{name}: {MISSING_SOURCE}")
                elif state == CURRENT:
                    print(f"{name}: {CURRENT}")
                else:
                    print(f"{name}: {_link(target, source, state, backup)}")
            except (OSError, SyncRefused) as exc:
                failures += 1
                print(f"{name}: error: {exc}", file=sys.stderr)
    return 1 if failures else 0


def check(codex_home: Path, roots: tuple[Path, ...]) -> int:
    skills_dir = codex_home / "skills"
    all_current = True
    for name in T0_SKILLS:
        try:
            state = classify(skills_dir / name, find_source(name, roots))
        except OSError as exc:
            all_current = False
            print(f"{name}: error: {exc}", file=sys.stderr)
            continue
        all_current = all_current and state == CURRENT
        print(f"{name}: {state}")
    return 0 if all_current else 1


def main(
    argv: list[str] | None = None,
    env: Mapping[str, str] | None = None,
    repo_root: Path | None = None,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("sync", "check"))
    args = parser.parse_args(argv)
    env = os.environ if env is None else env
    try:
        root = repo_root or resolve_project_root(__file__)
        codex_home = _home_dir(env, "CODEX_HOME", ".codex")
        claude_dir = _home_dir(env, "CLAUDE_CONFIG_DIR", ".claude")
        roots = (root / "skills", root / ".claude" / "skills", claude_dir / "skills")
        command = sync if args.command == "sync" else check
        return command(codex_home, roots)
    except (OSError, RuntimeError, SyncRefused) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
