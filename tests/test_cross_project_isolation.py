#!/usr/bin/env python3
"""Tests for the Project-ID stamp extractor (OI-1067).

Coverage
========
A. ``vnx_dispatch_extract_project_id`` extracts the Project-ID stamp.

The shell guard that read the stamp left with the markdown dispatcher. The rule
lives in the door: ``tests/test_dispatch_spec.py`` (Rule 2, project mismatch) and
``tests/test_dispatch_door_authority.py`` (pinned project and data root).
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent
META_SH = REPO_ROOT / "scripts" / "lib" / "dispatch_metadata.sh"


def _run_bash(snippet: str, env: dict | None = None) -> subprocess.CompletedProcess:
    full_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/")}
    if env:
        full_env.update(env)
    return subprocess.run(
        ["bash", "-c", snippet],
        env=full_env,
        capture_output=True,
        text=True,
    )


def _write_dispatch(path: Path, project_id: str | None) -> None:
    body = ["[[TARGET:A]]", "Track: A", "Role: backend-developer", "Gate: test-gate"]
    if project_id is not None:
        body.append(f"Project-ID: {project_id}")
    body.append("")
    body.append("Instruction:")
    body.append("noop")
    body.append("[[DONE]]")
    path.write_text("\n".join(body) + "\n")


# ── A. extractor ────────────────────────────────────────────────────────────

def test_extract_project_id_returns_stamped_value(tmp_path):
    d = tmp_path / "d.md"
    _write_dispatch(d, "tenant-a")
    out = _run_bash(
        f'set -euo pipefail; source "{META_SH}"; vnx_dispatch_extract_project_id "{d}"',
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "tenant-a"


def test_extract_project_id_returns_empty_for_legacy(tmp_path):
    d = tmp_path / "d.md"
    _write_dispatch(d, project_id=None)
    out = _run_bash(
        f'set -euo pipefail; source "{META_SH}"; vnx_dispatch_extract_project_id "{d}"',
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == ""


# ── B/C/D. validate guard cases ─────────────────────────────────────────────


# ── E. malformed expected pid ───────────────────────────────────────────────


# ── F. resolve_project_id ───────────────────────────────────────────────────


# ── G. assert_dir_under (path scoping invariant) ────────────────────────────
