#!/usr/bin/env python3
"""vnx handoff — prints the briefing of a handoff.md a person points it at.

One verb:
  vnx handoff show [--logdir DIR] [--terminal T0]
      Prints the briefing parsed from <logdir>/handoff.md
      (docs/operations/CONTEXT_ROTATION.md).

--logdir defaults to context_rotation.rotation_handoff_dir(), a directory
nothing writes any more; without a handoff there, the message names the
places that do hold one.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from vnx_cli import _engine


def _resolve_project_id(args: Any) -> str:
    pid = getattr(args, "project_id", None)
    if pid:
        return pid
    _engine.ensure_engine_on_path()
    from project_root import resolve_project_id as _resolve
    try:
        return _resolve(getattr(args, "project_dir", "."))
    except RuntimeError as exc:
        print(f"Error: --project-id not supplied and auto-resolution failed: {exc}", file=sys.stderr)
        sys.exit(2)


def _resolve_logdir(args: Any, project_id: str) -> Path:
    logdir = getattr(args, "logdir", None)
    if logdir:
        return Path(logdir)
    _engine.ensure_engine_on_path()
    from context_rotation import rotation_handoff_dir
    terminal = getattr(args, "terminal", "T0") or "T0"
    project_root = Path(getattr(args, "project_dir", ".")).resolve()
    return rotation_handoff_dir(project_id, terminal, project_root)


def _show(args: Any) -> int:
    logdir_arg = getattr(args, "logdir", None)

    # Defer project-id resolution: an explicit --logdir needs no project
    # context to read a handoff.md (it may point outside any VNX project
    # entirely, e.g. an archived handoff). Only resolve when falling back to
    # the default project_id+terminal-scoped logdir.
    logdir = Path(logdir_arg) if logdir_arg else _resolve_logdir(args, _resolve_project_id(args))

    _engine.ensure_engine_on_path()
    from handoff_reader import read_handoff, format_briefing

    handoff_path = logdir / "handoff.md"
    briefing = read_handoff(handoff_path)
    if briefing is None:
        print(f"No handoff found at {handoff_path}", file=sys.stderr)
        if not logdir_arg:
            print(
                "A T0 rotation writes daily-log/handoff.md in the project; "
                "use --logdir DIR to read the handoff.md in another directory.",
                file=sys.stderr,
            )
        return 1

    print(format_briefing(briefing))
    return 0


def vnx_handoff(args: Any) -> int:
    sub = getattr(args, "handoff_subcommand", None)
    if sub in (None, "show"):
        return _show(args)
    print(f"Unknown handoff subcommand: {sub}", file=sys.stderr)
    return 2
