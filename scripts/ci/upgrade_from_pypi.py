#!/usr/bin/env python3
"""Upgrade published VNX versions to a candidate wheel. Exit 0: all good, 1: an upgrade failed, 2: not run."""
from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import shlex
import sqlite3
import stat
import subprocess
import sys
import time
import urllib.request
from collections import namedtuple
from contextlib import closing
from pathlib import Path

PYPI_URL = "https://pypi.org/pypi/vnx-orchestration/json"
VERSION_RE = re.compile(r"\d+\.\d+\.\d+")
STAND_INS = ("launchctl", "systemctl", "tmux", "osascript", "open", "security", "claude")
SYSTEM_PATH = "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
CONTROL_STEPS = ("venv", "git-init", "git-commit", "install", "init", "doctor")
OLD_STEPS = CONTROL_STEPS + ("upgrade", "version", "dispatch-help", "dispatch-load")
AFTER_UPGRADE = ("version", "doctor", "dispatch-help", "dispatch-load")
FRESH_INSTALL = ("init", "doctor")  # the control world steps whose output is checked for markers
NO_AGENT = "no-such-agent"
OWN_EXIT_RULE = ("doctor", "dispatch-load")  # a non-zero exit can be the good answer here
BAD_MARKERS = ("Traceback (most recent call last)", "VNXDataDirMismatchWarning", "could not resolve a project_id")
Step = namedtuple("Step", "name code seconds stdout stderr")


def choose_versions(payload: object, candidate: str, count: int) -> list:
    number = lambda version: [int(part) for part in version.split(".")]  # 1.10.1 is above 1.9.1
    releases = payload.get("releases") if isinstance(payload, dict) else None
    if not isinstance(releases, dict):
        raise RuntimeError("PyPI gave a broken answer: no releases object")
    usable = []
    for version, files in releases.items():
        if not VERSION_RE.fullmatch(version) or number(version) >= number(candidate):
            continue
        if not isinstance(files, list) or not all(
                isinstance(f, dict) and isinstance(f.get("packagetype"), str) and isinstance(f.get("yanked"), bool)
                for f in files):
            raise RuntimeError(f"PyPI gave a broken answer for release {version}")
        if any(f["packagetype"] == "bdist_wheel" and not f["yanked"] for f in files):
            usable.append(version)
    if len(usable) < count:
        raise RuntimeError(f"only {len(usable)} of {count} old versions below {candidate} on PyPI")
    return [version for _, version in sorted(((number(v), v) for v in usable), reverse=True)][:count]


def read_pypi(fetch) -> object:
    error = None
    for attempt in range(3):
        try:
            return json.loads(fetch())
        except (OSError, ValueError, http.client.HTTPException) as exc:
            error = exc
            time.sleep(attempt)
    raise RuntimeError(f"PyPI did not answer with JSON after three tries: {error}")


def doctor_failing(stdout: str) -> "set | None":
    try:
        rows = [(c["name"], c["status"]) for c in json.loads(stdout)["checks"]]
        if not rows or not all(isinstance(n, str) and s in ("PASS", "WARN", "FAIL") for n, s in rows):
            return None
    except (ValueError, KeyError, TypeError):
        return None
    return {name for name, status in rows if status == "FAIL"}


def judge(steps: list, expected: tuple, candidate: "str | None" = None, control: "set | None" = None) -> tuple:
    """``(reasons, notes)``; ``candidate`` None is the control world, ``control`` None excuses no failing check."""
    ran = {step.name: step for step in steps}
    reasons, notes = [(name, f"{name} did not run") for name in expected if name not in ran], []
    reasons += [(s.name, f"{s.name} exited {s.code}") for s in steps if s.name not in OWN_EXIT_RULE and s.code != 0]
    failing = doctor_failing(ran["doctor"].stdout) if "doctor" in ran else None
    if "doctor" in ran and failing is None:
        reasons.append(("doctor", f"doctor --json printed no readable JSON (exit {ran['doctor'].code})"))
    elif "doctor" in ran and ran["doctor"].code != (1 if failing else 0):
        reasons.append(("doctor", f"doctor exited {ran['doctor'].code} with {len(failing)} failing checks"))
    load = ran.get("dispatch-load")
    if load and not (load.code == 1 and f"agent '{NO_AGENT}' not found" in load.stdout + load.stderr):
        reasons.append((load.name, f"dispatch-load exited {load.code} without exit 1 and 'agent not found'"))
    for step in (s for s in steps if s.name in (AFTER_UPGRADE if candidate else FRESH_INSTALL)):
        if candidate and step.name == "version" and f"vnx {candidate}" not in step.stdout.splitlines():
            reasons.append((step.name, f"vnx --version does not name {candidate}"))
        output = step.stdout + step.stderr
        reasons += [(step.name, f"{m!r} in the output of {step.name}") for m in BAD_MARKERS if m in output]
    for check in sorted(failing or ()) if candidate else ():
        if control is not None and check in control:
            notes.append(f"doctor check {check} fails in the control world too")
        else:
            reasons.append(("doctor", f"doctor check {check} fails after the upgrade"))
    return reasons, notes


def read_database(path: Path) -> "tuple | str":
    """``(user_version, {ordinary table: rows})``, or the reason why the file could not be read."""
    try:
        # mode=ro, not immutable=1: immutable skips the -wal file, where committed rows of a WAL store can be.
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            found = db.execute("PRAGMA integrity_check").fetchall()
            if found != [("ok",)]:
                return f"integrity_check is not ok: {found[:3]}"
            names = [row[1] for row in db.execute("PRAGMA main.table_list")
                     if row[2] == "table" and not row[1].startswith("sqlite_")]
            rows = {n: db.execute('SELECT COUNT(*) FROM "{}"'.format(n.replace('"', '""'))).fetchone()[0]
                    for n in names}
            return db.execute("PRAGMA user_version").fetchone()[0], rows
    except (sqlite3.Error, OSError) as exc:
        return f"does not open: {exc}"


def read_store(root: Path) -> dict:
    """Every regular ``*.db`` below the home and the project of a world, keyed by its path below ``root``."""
    found = {}

    def unlisted(exc: OSError) -> None:
        found[str(exc.filename)] = f"folder not listed: {exc}"

    for top in (root / "home", root / "project"):
        for folder, _, files in os.walk(top, onerror=unlisted):
            for path in (Path(folder) / f for f in files if f.endswith(".db")):
                key = path.relative_to(root).as_posix()
                try:
                    if stat.S_ISREG(path.lstat().st_mode):
                        found[key] = read_database(path)
                except OSError as exc:
                    found[key] = f"does not open: {exc}"
    return found


def judge_store(before: dict, after: dict) -> list:
    """Reasons why the store did not survive; no table is left out, the steps after the upgrade prune none."""
    reasons = [] if before else ["no SQLite file below home and project before the upgrade"]
    for name, old in sorted(before.items()):
        new = after.get(name)
        if isinstance(old, str):
            reasons.append(f"{name} was unreadable before the upgrade: {old}")
        elif new is None:
            reasons.append(f"{name} is gone after the upgrade")
        elif isinstance(new, str):
            reasons.append(f"{name} {new}")
        else:
            if new[0] < old[0]:
                reasons.append(f"{name} user_version went from {old[0]} down to {new[0]}")
            for table, rows in sorted(old[1].items()):
                if rows and table not in new[1]:
                    reasons.append(f"{name} table {table} with {rows} rows is gone")
                elif rows and new[1][table] < rows:
                    reasons.append(f"{name} table {table} went from {rows} to {new[1][table]} rows")
    return [("store", reason) for reason in reasons]


def build_env(home: Path, tmp: Path, path: str) -> dict:
    return {"HOME": str(home), "TMPDIR": str(tmp), "LANG": "en_US.UTF-8", "PATH": path}


def run_step(name: str, argv: list, env: dict, cwd: Path) -> Step:
    start = time.monotonic()
    try:
        done = subprocess.run(argv, env=env, cwd=cwd, capture_output=True, text=True, errors="replace",
                              stdin=subprocess.DEVNULL, timeout=600)
        code, out, err = done.returncode, done.stdout, done.stderr
    except (subprocess.TimeoutExpired, OSError) as exc:
        code, out, err = 127 if isinstance(exc, OSError) else 124, "", str(exc)
    return Step(name, code, time.monotonic() - start, out, err)


def run_world(root: Path, first: str, candidate: "Path | None") -> tuple:
    """``(steps, (store before, store after))``; the control world has no stores (None)."""
    home, tmp, project, venv = (root / n for n in ("home", "tmp", "project", "venv"))
    for folder in (home, tmp, project, root / "stand-ins"):
        folder.mkdir(parents=True)
    log = shlex.quote(str(root / "stand-ins.log"))
    for name in STAND_INS:
        version = '[ "$1" = --version ] && echo "2.0.0 (Claude Code)"\n' if name == "claude" else ""
        (root / "stand-ins" / name).write_text(f'#!/bin/sh\necho "{name} $*" >> {log}\n{version}exit 0\n')
        (root / "stand-ins" / name).chmod(0o755)
    env = build_env(home, tmp, f"{root / 'stand-ins'}:{venv / 'bin'}:{SYSTEM_PATH}")
    steps = []

    def step(name: str, *argv: object) -> None:
        done = run_step(name, [str(a) for a in argv], env, project)
        steps.append(done)
        print(f"{root.name}  {name}  exit={done.code}  {done.seconds:.1f}s", flush=True)

    pip, vnx = venv / "bin" / "pip", venv / "bin" / "vnx"
    step("venv", sys.executable, "-m", "venv", venv)
    step("git-init", "git", "init", "-q")
    step("git-commit", "git", "-c", "user.name=smoke", "-c", "user.email=smoke@example.invalid",
         "commit", "-q", "--allow-empty", "-m", "one commit")
    step("install", pip, "install", "--no-cache-dir", first)
    step("init", vnx, "init", "--non-interactive", "--project-dir", project, "--project-id", "smoke")
    before = read_store(root) if candidate else None
    if candidate:
        step("upgrade", pip, "install", "--no-cache-dir", "--upgrade", candidate)
        step("version", vnx, "--version")
    step("doctor", vnx, "doctor", "--json", "--project-dir", project)
    if candidate:
        step("dispatch-help", vnx, "dispatch-agent", "--help")
        step("dispatch-load", vnx, "dispatch-agent", "--agent", NO_AGENT, "--instruction", "x")
    return steps, (before, read_store(root)) if candidate else None


def trial(candidate: Path, version: str, old_versions: list, workdir: Path) -> int:
    base, _ = run_world(workdir / "control", str(candidate), None)
    control = next((doctor_failing(s.stdout) for s in base if s.name == "doctor"), None)
    worlds = [(old, run_world(workdir / f"from-{old}", f"vnx-orchestration=={old}", candidate))
              for old in old_versions]
    judged = [("control", base, judge(base, CONTROL_STEPS))]
    for old, (steps, (before, after)) in worlds:
        reasons, notes = judge(steps, OLD_STEPS, version, control)
        compared = sum(isinstance(v, tuple) and isinstance(after.get(k), tuple) for k, v in before.items())
        print(f"{old}: store: {compared} SQLite files compared")
        judged.append((old, steps, (reasons + judge_store(before, after), notes)))
    for label, steps, (reasons, notes) in judged:
        for step in (s for s in steps if any(name == s.name for name, _ in reasons)):
            print(f"--- last lines of {label} {step.name} ---", *(step.stdout + step.stderr).splitlines()[-30:], sep="\n")
        print(*(f"note {label}: {note}" for note in notes), sep="\n", end="\n" if notes else "")
        print(f"{label}: " + ("FAIL: " + "; ".join(r for _, r in reasons) if reasons else "OK"))
    return 1 if any(reasons for _, _, (reasons, _) in judged) else 0


def main(argv: "list | None" = None, fetch=lambda: urllib.request.urlopen(PYPI_URL, timeout=20).read()) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", required=True, type=Path)
    parser.add_argument("--workdir", required=True, type=Path)
    parser.add_argument("--old", action="append")
    parser.add_argument("--count", type=int, default=2)
    args = parser.parse_args(argv)
    try:
        candidate = args.candidate.resolve()
        named = re.fullmatch(r"vnx_orchestration-(\d+\.\d+\.\d+)-.+\.whl", candidate.name)
        if not (named and candidate.is_file() and args.count > 0 and all(map(VERSION_RE.fullmatch, args.old or []))):
            raise RuntimeError("need a vnx_orchestration X.Y.Z wheel, --count of 1 or more and each --old as X.Y.Z")
        old = args.old or choose_versions(read_pypi(fetch), named[1], args.count)
        print(f"candidate {named[1]}, old versions: {', '.join(old)}", flush=True)
        return trial(candidate, named[1], old, args.workdir.resolve())
    except (RuntimeError, OSError) as exc:
        print(f"NOT RUN: {exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
