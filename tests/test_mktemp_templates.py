"""The shipped shell code makes its temp files under TMPDIR and stops when it cannot.

A builder sandbox refuses the Darwin user temp dir that a bare ``mktemp`` writes
to (ADR-100 amendment A1), and a failed ``mktemp`` must never read as "changed"
or "up to date".
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
BLOCKS = REPO / "scripts" / "lib" / "vnx_marked_blocks.sh"
HELPER = REPO / "scripts" / "vnx_shell_helper.sh"
VNX = REPO / "bin" / "vnx"
BEGIN, END = "<!-- B -->", "<!-- E -->"
ORIGINAL = f"keep\n{BEGIN}\nold\n{END}\n"
UPSERT = 'source "$1"; vnx_upsert_marked_block "$2" "$3" "$4" "$5"'


def _shim(tmp_path: Path, monkeypatch, name: str, body: str) -> None:
    shim = tmp_path / "shim"
    shim.mkdir(exist_ok=True)
    (shim / name).write_text(f"#!/bin/sh\n{body}\n")
    (shim / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim}{os.pathsep}{os.environ['PATH']}")


@pytest.fixture
def files(tmp_path):
    target, snippet = tmp_path / "target.md", tmp_path / "snippet.md"
    target.write_text(ORIGINAL)
    snippet.write_text("new\n")
    return target, snippet


def _upsert(target: Path, snippet: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-c", UPSERT, "_", str(BLOCKS), str(target), str(snippet), BEGIN, END],
        capture_output=True, text=True,
    )


def test_upsert_makes_its_temp_files_under_tmpdir(tmp_path, monkeypatch, files):
    log = tmp_path / "mktemp.log"
    _shim(tmp_path, monkeypatch, "mktemp",
          f'echo "$*" >> "{log}"\nexec {shutil.which("mktemp")} "$@"')
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setenv("TMPDIR", str(scratch))

    assert _upsert(*files).returncode == 2
    assert log.read_text().splitlines() == [f"{scratch}/vnx.XXXXXX"] * 2
    assert list(scratch.iterdir()) == []


@pytest.mark.parametrize("failing_call", [1, 2])
def test_upsert_fails_when_mktemp_fails(tmp_path, monkeypatch, files, failing_call):
    count = tmp_path / "count"
    _shim(tmp_path, monkeypatch, "mktemp",
          f'echo x >> "{count}"\n[ "$(wc -l < "{count}")" -eq {failing_call} ] && exit 1\n'
          f'exec {shutil.which("mktemp")} "$@"')

    result = _upsert(*files)

    assert result.returncode == 3, result.stderr
    assert "mktemp failed" in result.stderr
    assert files[0].read_text() == ORIGINAL


@pytest.mark.parametrize("tool,step", [("awk", "rewrite"), ("mv", "replace"), ("cmp", "compare")])
def test_upsert_fails_when_a_write_step_fails(tmp_path, monkeypatch, files, tool, step):
    _shim(tmp_path, monkeypatch, tool, "exit 2")

    result = _upsert(*files)

    assert result.returncode == 3, result.stderr
    assert f"{step} failed" in result.stderr
    assert files[0].read_text() == ORIGINAL


def test_upsert_fails_when_the_snippet_cannot_be_read(tmp_path, files):
    result = _upsert(files[0], tmp_path / "absent.md")

    assert result.returncode == 3, result.stderr
    assert files[0].read_text() == ORIGINAL


@pytest.mark.parametrize("flag", [[], ["--apply"]], ids=["dry-run", "apply"])
def test_role_sync_aborts_when_mktemp_fails(tmp_path, monkeypatch, flag):
    _shim(tmp_path, monkeypatch, "mktemp", "exit 1")
    project = tmp_path / "project"
    (project / ".claude" / "terminals" / "T0").mkdir(parents=True)

    result = subprocess.run(
        ["bash", str(VNX), "role", "sync", *flag, "--project-dir", str(project)],
        capture_output=True, text=True, cwd=str(project),
    )

    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert "mktemp failed" in output
    assert "would sync" not in output
    assert not list(project.rglob("AGENTS.md"))


def test_shell_helper_uninstall_keeps_the_rc_file_when_mktemp_fails(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    install = subprocess.run(["bash", str(HELPER), "--shell", "zsh"], capture_output=True, text=True)
    assert install.returncode == 0, install.stdout + install.stderr
    before = (home / ".zshrc").read_text()
    _shim(tmp_path, monkeypatch, "mktemp", "exit 1")

    result = subprocess.run(
        ["bash", str(HELPER), "--uninstall", "--shell", "zsh"], capture_output=True, text=True,
    )

    assert result.returncode != 0
    assert "mktemp failed" in result.stderr
    assert (home / ".zshrc").read_text() == before
