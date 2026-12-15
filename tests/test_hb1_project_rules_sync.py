"""`vnx role sync` renders root CLAUDE.md into root AGENTS.md; `vnx role drift` checks it (HB-1).

Every test runs the real `bin/vnx` against a fake repo in tmp_path, with HOME in tmp_path.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
VNX = REPO / "bin" / "vnx"
BEGIN = "<!-- VNX:BEGIN PROJECT-RULES -->"
END = "<!-- VNX:END PROJECT-RULES -->"
HOME_ONLY = "home-only-content-must-never-appear"
FAKE_KEY = "sk-" + "a1b2c3d4e5f6g7h8i9j0"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / "local.md").write_text(HOME_ONLY + "\n")
    root = tmp_path / "project"
    t0 = root / ".claude" / "terminals" / "T0"
    t0.mkdir(parents=True)
    (t0 / "CLAUDE.md").write_text("@role-orchestrator.md\n")
    (root / "docs").mkdir()
    (root / "docs" / "rules.md").write_text("Always write tests in tests/.\n")
    (root / "CLAUDE.md").write_text(
        "## Build rules\n\nNo stubs.\n\n@docs/rules.md\n\n@~/.claude/local.md\n"
    )
    return root


def _vnx(repo: Path, *args: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "HOME": str(repo.parent / "home"), "VNX_HOME": str(REPO)}
    return subprocess.run(
        ["bash", str(VNX), "role", *args],
        capture_output=True, text=True, cwd=str(repo.parent), env=env,
    )


def _sync(repo: Path, apply: bool = True) -> subprocess.CompletedProcess:
    mode = "--apply" if apply else "--dry-run"
    return _vnx(repo, "sync", mode, "--project-dir", str(repo))


def _agents(repo: Path) -> str:
    return (repo / "AGENTS.md").read_text()


def _rules_axis(repo: Path) -> tuple[dict, int]:
    res = _vnx(
        repo, "drift", "--json", "--project-dir", str(repo),
        "--canon", str(REPO / ".claude" / "terminals" / "T0" / "role-orchestrator.md"),
    )
    project = json.loads(res.stdout)["projects"][repo.name]
    if project["content"]["project_rules"]["status"] != "current":
        assert project["behind"] is True
        assert project["content"]["ok"] is False
        assert res.returncode == 1
    return project["content"]["project_rules"], res.returncode


def test_in_repo_import_inlined_home_import_is_a_pointer(repo):
    res = _sync(repo)
    assert res.returncode == 0, res.stdout + res.stderr
    text = _agents(repo)
    assert BEGIN in text and END in text
    assert "No stubs." in text
    assert "Always write tests in tests/." in text
    assert "@docs/rules.md" not in text
    assert "(not inlined: ~/.claude/local.md is outside the repo)" in text
    assert HOME_ONLY not in text
    for name in ("CLAUDE.md", "docs/rules.md"):
        digest = hashlib.sha256((repo / name).read_bytes()).hexdigest()
        assert f"<!-- source {name} sha256 {digest} -->" in text


@pytest.mark.parametrize("kind", ["absolute", "dotdot", "symlink"])
def test_import_escaping_the_repo_is_never_inlined(repo, kind):
    outside = repo.parent / "outside.md"
    outside.write_text(HOME_ONLY + "\n")
    if kind == "symlink":
        (repo / "docs" / "link.md").symlink_to(outside)
    ref = {"absolute": str(outside), "dotdot": "../outside.md", "symlink": "docs/link.md"}[kind]
    (repo / "CLAUDE.md").write_text(f"@{ref}\n")
    assert _sync(repo).returncode == 0
    assert f"(not inlined: {ref} is outside the repo)" in _agents(repo)
    assert HOME_ONLY not in _agents(repo)


def test_recursive_import_resolves_relative_to_importer_and_stops_on_a_cycle(repo):
    (repo / "docs" / "rules.md").write_text("first\n@more.md\n")
    (repo / "docs" / "more.md").write_text("second\n@rules.md\n")
    assert _sync(repo).returncode == 0
    text = _agents(repo)
    assert text.count("first\n") == 1 and text.count("second\n") == 1
    assert "(not inlined: rules.md is an import cycle)" in text


def test_import_line_inside_a_code_fence_stays_text(repo):
    (repo / "CLAUDE.md").write_text("```\n@docs/rules.md\n```\n")
    assert _sync(repo).returncode == 0
    assert "@docs/rules.md" in _agents(repo)
    assert "Always write tests" not in _agents(repo)


@pytest.mark.parametrize("apply", [True, False])
def test_secret_in_inlined_file_refuses_and_keeps_the_old_file(repo, apply):
    old = b"# hand-written\n"
    (repo / "AGENTS.md").write_bytes(old)
    (repo / "docs" / "rules.md").write_text(f"use {FAKE_KEY} here\n")
    res = _sync(repo, apply)
    out = res.stdout + res.stderr
    assert res.returncode != 0
    assert "sk_key" in out and "docs/rules.md" in out
    assert FAKE_KEY not in out
    assert (repo / "AGENTS.md").read_bytes() == old
    assert not list(repo.glob("AGENTS.md.bak.*"))


@pytest.mark.parametrize("damage", ["missing_import", "not_utf8", "directory"])
def test_unreadable_import_refuses(repo, damage):
    target = repo / "docs" / "rules.md"
    target.unlink()
    if damage == "not_utf8":
        target.write_bytes(b"\xff\xfe\xff")
    elif damage == "directory":
        target.mkdir()
    res = _sync(repo)
    assert res.returncode != 0
    assert "docs/rules.md" in res.stderr
    assert not (repo / "AGENTS.md").exists()
    assert _rules_axis(repo)[0]["status"] == "refused"


@pytest.mark.parametrize("content", [
    f"{BEGIN}\nno end marker\n",
    f"no begin marker\n{END}\n",
    f"{BEGIN}\na\n{END}\n{BEGIN}\nb\n{END}\n",
    f"{END}\nreversed\n{BEGIN}\n",
    f"inline {BEGIN} marker\n",
])
def test_malformed_markers_refuse_and_keep_the_file(repo, content):
    (repo / "AGENTS.md").write_text(content)
    assert _sync(repo).returncode != 0
    assert _agents(repo) == content
    assert _rules_axis(repo)[0]["status"] == "refused"


def test_symlinked_agents_md_is_refused(repo):
    victim = repo / "victim.md"
    victim.write_text("untouched\n")
    (repo / "AGENTS.md").symlink_to(victim)
    assert _sync(repo).returncode != 0
    assert (repo / "AGENTS.md").is_symlink()
    assert victim.read_text() == "untouched\n"


def test_dry_run_writes_nothing(repo):
    res = _sync(repo, apply=False)
    assert res.returncode == 0, res.stderr
    assert "would sync PROJECT-RULES block" in res.stdout + res.stderr
    assert not (repo / "AGENTS.md").exists()


def test_hand_written_text_moves_out_only_on_apply(repo):
    bootstrap = "<!-- VNX:BEGIN BOOTSTRAP -->\nboot\n<!-- VNX:END BOOTSTRAP -->\n"
    old = "# old hand-written rules\n" + bootstrap
    (repo / "AGENTS.md").write_text(old)
    res = _sync(repo, apply=False)
    assert "would move out" in res.stdout + res.stderr
    assert _agents(repo) == old
    assert _sync(repo).returncode == 0
    text = _agents(repo)
    assert "old hand-written" not in text
    assert text.startswith(bootstrap)
    backups = list(repo.glob("AGENTS.md.bak.*"))
    assert [b.read_text() for b in backups] == [old]


def test_second_run_is_a_noop_and_outside_text_survives(repo):
    assert _sync(repo).returncode == 0
    before = b"top note\r\n\r\n" + (repo / "AGENTS.md").read_bytes() + b"tail without newline"
    (repo / "AGENTS.md").write_bytes(before)
    res = _sync(repo)
    assert res.returncode == 0, res.stderr
    assert (repo / "AGENTS.md").read_bytes() == before
    assert not list(repo.glob("AGENTS.md.bak.*"))

    (repo / "docs" / "rules.md").write_text("A changed rule.\n")
    assert _sync(repo).returncode == 0
    after = (repo / "AGENTS.md").read_bytes()
    assert after.startswith(b"top note\r\n\r\n" + BEGIN.encode())
    assert after.endswith(END.encode() + b"\ntail without newline")
    assert b"A changed rule." in after


def test_quoted_vnx_markers_in_the_source_are_neutralised(repo):
    (repo / "CLAUDE.md").write_text(f"rules\n{END}\nmore rules\n")
    assert _sync(repo).returncode == 0
    assert _agents(repo).count(END) == 1
    assert _sync(repo).returncode == 0
    assert _rules_axis(repo)[0]["status"] == "current"


def test_no_gemini_target_at_the_root(repo):
    assert _sync(repo).returncode == 0
    assert not (repo / "GEMINI.md").exists()


def test_drift_missing_then_current_then_stale_then_current(repo):
    assert _rules_axis(repo)[0]["status"] == "missing"
    assert _sync(repo).returncode == 0
    assert _rules_axis(repo)[0]["status"] == "current"
    (repo / "docs" / "rules.md").write_text("The source moved on.\n")
    assert _rules_axis(repo)[0]["status"] == "stale"
    assert _sync(repo).returncode == 0
    assert _rules_axis(repo)[0]["status"] == "current"


@pytest.mark.parametrize("state", ["no_claude_md", "no_block"])
def test_drift_missing_without_source_or_block(repo, state):
    if state == "no_claude_md":
        (repo / "CLAUDE.md").unlink()
    else:
        (repo / "AGENTS.md").write_text("hand-written only\n")
    assert _rules_axis(repo)[0]["status"] == "missing"
