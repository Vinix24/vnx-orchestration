"""AG-1z: no helper and no caller guesses ``vnx-dev`` when no tenant is named."""

import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts" / "lib"))

import project_scope  # noqa: E402


def test_empty_env_refuses_and_names_the_fix(monkeypatch):
    for value in (None, ""):
        if value is None:
            monkeypatch.delenv("VNX_PROJECT_ID", raising=False)
        else:
            monkeypatch.setenv("VNX_PROJECT_ID", value)
        with pytest.raises(project_scope.TenantUnresolved) as excinfo:
            project_scope.current_project_id()
        assert "VNX_PROJECT_ID" in str(excinfo.value) and "vnx init" in str(excinfo.value)


def test_env_value_is_returned(monkeypatch):
    monkeypatch.setenv("VNX_PROJECT_ID", "other")
    assert project_scope.current_project_id() == "other"


def test_invalid_env_value_stays_a_value_error(monkeypatch):
    monkeypatch.setenv("VNX_PROJECT_ID", "Bad ID")
    with pytest.raises(ValueError):
        project_scope.current_project_id()


def test_default_constant_is_gone():
    assert not hasattr(project_scope, "DEFAULT_PROJECT")


def _snapshot(state: Path) -> dict:
    # The *.lock file is the flock handle, not data.
    return {p.name: p.read_bytes() for p in state.iterdir() if p.suffix != ".lock"}


@pytest.mark.parametrize("script, args", [
    ("generate_suggested_edits.py", []),
    ("apply_suggested_edits.py", ["accept", "1"]),
    ("apply_suggested_edits.py", ["reconcile"]),
    ("apply_suggested_edits.py", ["remeasure"]),
])
def test_caller_without_a_tenant_refuses_and_writes_nothing(tmp_path, script, args):
    # A copy of scripts/ in a bare tree: no .vnx-project-id marker above it and a
    # state dir that is not a <.vnx-data>/<pid>/state layout.
    tree = tmp_path / "tree"
    shutil.copytree(REPO_ROOT / "scripts", tree / "scripts",
                    ignore=shutil.ignore_patterns("__pycache__"))
    state = tmp_path / "store" / "state"
    state.mkdir(parents=True)
    sqlite3.connect(state / "quality_intelligence.db").close()
    status = "pending" if "accept" in args else "approved"
    (state / "pending_edits.json").write_text(
        '{"edits": [{"id": 1, "category": "role", "status": "%s", "dispatch_id": "d1"}]}' % status)
    (state / "edit_history.json").write_text('[{"id": 1}]')
    before = _snapshot(state)
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("VNX_", "CLAUDE_")) and k not in ("PROJECT_ROOT", "PYTHONPATH")}
    env.update(HOME=str(tmp_path / "home"), VNX_HOME=str(tree), VNX_STATE_DIR=str(state),
               VNX_DATA_DIR=str(state.parent), VNX_DATA_DIR_EXPLICIT="1", PROJECT_ROOT=str(tree))

    proc = subprocess.run([sys.executable, str(tree / "scripts" / script), *args],
                          cwd=tree, env=env, capture_output=True, text=True, timeout=120)

    assert proc.returncode != 0, proc.stdout + proc.stderr
    assert "Refused" in proc.stderr and "VNX_PROJECT_ID" in proc.stderr, proc.stderr
    assert _snapshot(state) == before
