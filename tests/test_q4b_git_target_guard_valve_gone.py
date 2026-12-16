"""The removed git-target-guard valve has no effect (config-een-oppervlak PR-Q4, part b).

This is the one test file that still names the old valve: it sets it in a
dispatch context and proves the main checkout is still refused. The suite stays
out of the guard's reach another way: ``tests/conftest.py`` removes the dispatch
id from the environment at import, so neither the pytest process nor any child
it spawns is a dispatch.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts" / "lib"))

import git_target_guard
from git_target_guard import DispatchTargetsMainCheckoutError, guard_git_cwd, guard_git_target

OLD_NAME = "VNX_GIT_TARGET_GUARD"
DISPATCH_ID_NAMES = ("VNX_CURRENT_DISPATCH_ID", "VNX_DISPATCH_ID")
# Read at collection, before any per-test fixture runs: only the conftest
# import-time removal can make these empty when pytest starts with an id.
_AMBIENT_AT_IMPORT = {name: os.environ.get(name) for name in DISPATCH_ID_NAMES}


def _main_checkout(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    return repo


@pytest.mark.parametrize("value", ["0", "off", "false", "no"])
def test_old_name_does_not_disable_the_guard(tmp_path, monkeypatch, value):
    repo = _main_checkout(tmp_path)
    monkeypatch.setenv("VNX_CURRENT_DISPATCH_ID", "dlv-q4b-probe")
    monkeypatch.setenv(OLD_NAME, value)
    with pytest.raises(DispatchTargetsMainCheckoutError):
        guard_git_target(repo)
    with pytest.raises(DispatchTargetsMainCheckoutError):
        guard_git_cwd(None)


def test_guard_module_has_no_valve():
    assert not hasattr(git_target_guard, "guard_enabled")
    for path in (p for p in (REPO / "scripts").rglob("*.py") if p.is_file()):
        assert OLD_NAME not in path.read_text(encoding="utf-8"), path


def test_suite_process_is_no_dispatch_at_import():
    assert _AMBIENT_AT_IMPORT == {name: None for name in DISPATCH_ID_NAMES}


def test_child_process_sees_no_dispatch_id():
    probe = "import os; print(repr([os.environ.get(n) for n in %r]))" % (DISPATCH_ID_NAMES,)
    out = subprocess.run([sys.executable, "-c", probe], check=True, capture_output=True, text=True)
    assert out.stdout.strip() == "[None, None]"
