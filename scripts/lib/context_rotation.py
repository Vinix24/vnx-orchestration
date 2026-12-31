#!/usr/bin/env python3
"""Where `vnx handoff show` looks for a handoff when no --logdir is given.

rotation_handoff_dir() gives that directory for a project and a terminal, and
refuses a terminal name that is not a bare path component. Nothing writes a
handoff there: docs/operations/T0_CONTEXT_ROTATION.md describes the rotation.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Optional

# Self-bootstrap: make this module importable both as `scripts.lib.context_rotation`
# (namespace package from repo root, e.g. `python3 -c "import scripts.lib.context_rotation"`)
# and via the test convention of prepending scripts/lib to sys.path directly. Either
# way, this module's OWN sibling import (vnx_paths) needs scripts/lib on
# sys.path — mirrors scripts/lib/vnx_paths.py's bootstrap.
_LIB_DIR = Path(__file__).resolve().parent
_SCRIPTS_DIR = _LIB_DIR.parent
for _p in (str(_LIB_DIR), str(_SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from vnx_paths import resolve_central_data_dir, _resolve_state_root  # noqa: E402

DEFAULT_TERMINAL = "T0"
_ROTATION_SUBDIR = ("rotation_handovers",)

# A terminal name becomes a path component in rotation_handoff_dir. The CLI
# `--terminal` flag (vnx handoff show) is untrusted input — a value like
# "../../../../.ssh/x" would otherwise let a caller reach files outside the
# central data dir (path traversal). Only a bare identifier is accepted; no
# separators, no "..".
_TERMINAL_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _validate_terminal(terminal: str) -> str:
    """Reject any terminal value that isn't a safe, bare path component."""
    if not isinstance(terminal, str) or not _TERMINAL_NAME_RE.match(terminal):
        raise ValueError(
            f"invalid terminal name {terminal!r}: must match {_TERMINAL_NAME_RE.pattern!r}"
        )
    return terminal


# ---------------------------------------------------------------------------
# Path helpers (all project_id-scoped, resolved via the SAME canonical
# resolver every other VNX surface uses — vnx_paths._resolve_state_root —
# anchored on `project_root`. This deliberately does NOT hardcode
# ~/.vnx-data/<project_id>: that central path is only used when this project
# ALREADY resolves there (existing central install). For a project that
# currently lives in project-local state, forcing the central path
# would name a ~/.vnx-data/<project_id> this project does not use; once
# that dir exists, vnx_paths' existence-gated central branch
# would prefer that now-existing (but empty) dir over the project's real
# store for every subsequent `vnx track`/`vnx horizon`/`status` call: a
# state-store split-brain (ADR-026 / central-store class). `terminal` is
# validated via _validate_terminal() in rotation_handoff_dir — it is the
# single choke point untrusted --terminal input passes through before
# becoming a path component.
# ---------------------------------------------------------------------------

def _project_data_root(project_id: str, project_root: Optional[Path] = None) -> Path:
    """Resolve the data root THIS project already uses (central or
    project-local) — never forces ~/.vnx-data/<project_id> into existence when
    the project doesn't already resolve there. `project_root` defaults to the
    current working directory when not supplied.
    """
    resolve_central_data_dir(project_id)  # validate project_id shape (ADR-007); raises ValueError on malformed input
    root = Path(project_root) if project_root is not None else Path.cwd()
    return _resolve_state_root(project_id, root)


def rotation_handoff_dir(
    project_id: str, terminal: str = DEFAULT_TERMINAL, project_root: Optional[Path] = None
) -> Path:
    terminal = _validate_terminal(terminal)
    return _project_data_root(project_id, project_root).joinpath(*_ROTATION_SUBDIR, terminal)
