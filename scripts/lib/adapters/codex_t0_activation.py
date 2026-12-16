#!/usr/bin/env python3
"""Admission of a codex T0: ``check`` passes only on a proof record that is still current (HB-5a).

``vnx start`` runs ``check`` before it stops a session or builds a codex T0; a non-zero exit refuses it.
HB-5b writes the record, this reads it: tamper-evidence and a start gate; a state-dir writer can forge it.

Record: ``<state_dir>/codex_t0_activation.json`` (state dir from ``vnx_paths``), one JSON object::

    {"schema_version": 1,
     "codex_cli_version": "0.177.0",                 # first x.y.z token of `codex --version`
     "hooks_json_sha256": "<hex>",                   # $CODEX_HOME/hooks.json, else ~/.codex/hooks.json
     "guard_sha256": {"<file in scripts/hooks/>": "<hex>", ...},  # at least GUARDS
     "live_test": {"refusals": {"raw_claude_spawn": true, "write_outside_scope": true,
                                "subagent_spawn": true},
                   "permitted_command_ok": true, "ran_at": "<ISO-8601 UTC>", "ran_by": "<who>"}}

A refusal counts only as JSON ``true``. Exit 0 means ``activated``; every other outcome is one
named state with its own exit code (``EXIT``), also once the codex version, ``hooks.json`` or
a recorded guard script differs from what was proven.

``GUARDS`` also holds ``codex_hook_adapter.py``: the translation from codex events to guard input is
part of what the live test proved (OI-3400). A record from before it was added misses that entry
and is ``record_unreadable``; on purpose, the proof must be earned again by a new live test.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

RECORD = "codex_t0_activation.json"
SCHEMA_VERSION = 1
GUARDS = ("pretooluse_block_raw_claude_spawn.sh", "pretooluse_worker_scope_enforce.sh",
          "pretooluse_block_subagent.sh", "codex_hook_adapter.py")
REFUSALS = ("raw_claude_spawn", "write_outside_scope", "subagent_spawn")
HOOKS_DIR = Path(__file__).resolve().parents[2] / "hooks"
EXIT = {"activated": 0, "no_record": 10, "record_unreadable": 11, "live_test_failed": 12,
        "cli_version_changed": 13, "hooks_changed": 14, "guard_changed": 15, "cli_version_unreadable": 16}
_HEX = re.compile(r"[0-9a-f]{64}")
_GUARD_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")


class Status(NamedTuple):
    state: str  # "activated" is the only admitting value
    detail: str


def codex_cli_version() -> str:
    """The installed codex version; raises ``ValueError`` when it cannot be read."""
    try:
        done = subprocess.run(["codex", "--version"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(str(exc)) from exc
    match = re.search(r"\d+\.\d+\.\d+\S*", done.stdout)
    if done.returncode != 0 or not match:
        raise ValueError(f"exit {done.returncode}, output {done.stdout.strip()[:80]!r}")
    return match.group(0)


def _sha256(path: Path) -> Optional[str]:
    """The file's digest, ``None`` when it cannot be read (never equal to a recorded digest)."""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:  # vnx-silent-except: None is the "changed" outcome the caller reports
        return None


def _ok(value: object, pattern: re.Pattern = re.compile(r".+", re.S)) -> bool:
    return isinstance(value, str) and bool(pattern.fullmatch(value))


def _record_problem(record: object) -> Optional[str]:
    """Why the record is malformed, or ``None`` when its shape is valid."""
    if not isinstance(record, dict) or record.get("schema_version") != SCHEMA_VERSION:
        return "not an object with schema_version 1"
    guards, live = record.get("guard_sha256"), record.get("live_test")
    if not _ok(record.get("codex_cli_version")) or not _ok(record.get("hooks_json_sha256"), _HEX):
        return "codex_cli_version or hooks_json_sha256 missing or malformed"
    if not isinstance(guards, dict) or not set(GUARDS) <= set(guards) \
            or not all(_ok(n, _GUARD_NAME) and _ok(d, _HEX) for n, d in guards.items()):
        return "guard_sha256 misses a required guard or has a malformed entry"
    if not isinstance(live, dict) or not isinstance(live.get("refusals"), dict) \
            or not _ok(live.get("ran_at")) or not _ok(live.get("ran_by")):
        return "live_test, its refusals, ran_at or ran_by missing"
    return None


def check(state_dir: Path, hooks_dir: Path = HOOKS_DIR) -> Status:
    path = Path(state_dir) / RECORD
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return Status("no_record", f"{path} does not exist")
    except (OSError, ValueError) as exc:
        return Status("record_unreadable", f"{path}: {exc}")
    if problem := _record_problem(record):
        return Status("record_unreadable", f"{path}: {problem}")
    live = record["live_test"]
    failed = [name for name in REFUSALS if live["refusals"].get(name) is not True]
    if failed or live.get("permitted_command_ok") is not True:
        return Status("live_test_failed", f"not refused: {failed}, "
                      f"permitted_command_ok={live.get('permitted_command_ok')!r}")
    try:
        version = codex_cli_version()
    except ValueError as exc:
        return Status("cli_version_unreadable", str(exc))
    if version != record["codex_cli_version"]:
        return Status("cli_version_changed", f"recorded {record['codex_cli_version']}, now {version}")
    hooks_json = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "hooks.json"
    if _sha256(hooks_json) != record["hooks_json_sha256"]:
        return Status("hooks_changed", f"{hooks_json} differs from the proven digest or is unreadable")
    changed = sorted(name for name, digest in record["guard_sha256"].items()
                     if _sha256(Path(hooks_dir) / name) != digest)
    if changed:
        return Status("guard_changed", f"differs from the proven digest or is unreadable: {changed}")
    return Status("activated", f"proven by {live['ran_by']} at {live['ran_at']}")


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Is a codex T0 allowed to start (HB-5a)?")
    parser.add_argument("action", choices=["check"])
    parser.add_argument("--state-dir", type=Path)
    args = parser.parse_args(argv)
    try:
        from vnx_paths import resolve_state_dir
        state_dir = args.state_dir or resolve_state_dir()
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"record_unreadable: state dir unresolved: {exc}", file=sys.stderr)
        return EXIT["record_unreadable"]
    status = check(state_dir)
    print(f"{status.state}: {status.detail}", file=sys.stdout if status.state == "activated" else sys.stderr)
    return EXIT[status.state]


if __name__ == "__main__":
    sys.exit(main())
