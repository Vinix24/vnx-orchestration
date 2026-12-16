"""No read of VNX_T0_ROTATION is left in the code (ADR-087).

The switch is deleted with the no-op Stop hook ``session_stop_rotation.py`` it gated.
A scan over the Python of ``scripts/`` and ``vnx_cli/`` and over the bash
of ``scripts/`` and ``.claude/settings.json`` finds no read: ``os.environ.get/[...]/
setdefault/pop``, ``os.getenv``, ``in os.environ``, the ``from os import environ/getenv``
forms, and a ``$VAR`` / ``${VAR...}`` expansion.
"""
from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
NAME = "VNX_T0_ROTATION"
sys.path.insert(0, str(ROOT / "scripts" / "ci"))
from check_env_reads import python_reads  # the one AST reader lives in the env-read check

PY_DIRS = ("scripts", "vnx_cli")
_SKIP_PARTS = {"__pycache__", "node_modules", ".venv"}


def _files(base: str, pattern: str):
    for path in (ROOT / base).rglob(pattern):
        if not _SKIP_PARTS.intersection(path.parts):
            yield path


def shell_reads(text: str, name: str) -> int:
    return len(re.findall(r"\$\{?" + re.escape(name) + r"(?![A-Za-z0-9_])", text))


def test_no_python_read_of_the_deleted_variable():
    hits = []
    for base in PY_DIRS:
        for path in _files(base, "*.py"):
            n = python_reads(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)), NAME)
            if n:
                hits.append(f"{path.relative_to(ROOT)}: {n}")
    assert not hits, f"{NAME} is read in: {hits}"


def test_no_shell_read_of_the_deleted_variable():
    hits = []
    paths = list(_files("scripts", "*.sh")) + [ROOT / ".claude" / "settings.json"]
    for path in paths:
        n = shell_reads(path.read_text(encoding="utf-8"), NAME)
        if n:
            hits.append(f"{path.relative_to(ROOT)}: {n}")
    assert not hits, f"{NAME} is expanded in: {hits}"


def test_the_stop_hook_script_and_its_settings_entry_are_gone():
    assert not (ROOT / "scripts" / "hooks" / "session_stop_rotation.py").exists()
    assert "session_stop_rotation" not in (ROOT / ".claude" / "settings.json").read_text(encoding="utf-8")


@pytest.mark.parametrize("source,expected", [
    ('import os\nos.environ.get("VNX_X")', 1),
    ('import os\nos.environ["VNX_X"]', 1),
    ('import os\nos.getenv("VNX_X", "0")', 1),
    ('import os\nos.environ.setdefault("VNX_X", "1")', 1),
    ('import os\nos.environ.pop("VNX_X", None)', 1),
    ('import os\n"VNX_X" in os.environ', 1),
    ('from os import environ\nenviron.get("VNX_X")', 1),
    ('from os import getenv as g\ng("VNX_X")', 1),
    ('import os\nos.environ.get("VNX_Y")', 0),
])
def test_the_scanner_sees_every_read_form(source, expected):
    assert python_reads(ast.parse(source), "VNX_X") == expected


@pytest.mark.parametrize("text,expected", [
    ('if [ "$VNX_X" = 1 ]', 1), ("echo ${VNX_X:-}", 1), ("echo ${VNX_X}", 1),
    ("echo $VNX_XY", 0), ("echo VNX_X", 0),
])
def test_the_shell_scanner_sees_every_expansion(text, expected):
    assert shell_reads(text, "VNX_X") == expected
