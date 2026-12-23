"""Codex builders read the worktree CLAUDE.md as their project doc (t0-context-diet CD-8).

Codex reads AGENTS.md, which a worktree never contains (gitignored in vnx, untracked in
mission-control). The builder argv therefore sets ``project_doc_fallback_filenames``; the review
argv must not, because a reviewer is kept away from instruction files.
"""

from __future__ import annotations

import sys
import tomllib
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))

from adapters.codex_adapter import CodexAdapter
from codex_review_argv import codex_review_argv_prefix

OVERRIDE = 'project_doc_fallback_filenames=["CLAUDE.md"]'


def _has_adjacent_pair(argv: list[str]) -> bool:
    return any(a == "-c" and b == OVERRIDE for a, b in zip(argv, argv[1:]))


@pytest.mark.parametrize("model", ["", "gpt-x"])
def test_build_cmd_sets_project_doc_fallback(model):
    assert _has_adjacent_pair(CodexAdapter._build_cmd(model))


def test_model_override_is_kept_alongside_the_fallback():
    cmd = CodexAdapter._build_cmd("gpt-x")
    assert _has_adjacent_pair(cmd)
    assert any(a == "-c" and b == 'model="gpt-x"' for a, b in zip(cmd, cmd[1:]))


def test_fallback_value_parses_as_toml_list():
    assert tomllib.loads(OVERRIDE) == {"project_doc_fallback_filenames": ["CLAUDE.md"]}


def test_review_argv_has_no_project_doc_fallback():
    assert not any("project_doc_fallback_filenames" in a for a in codex_review_argv_prefix(cwd=None))
