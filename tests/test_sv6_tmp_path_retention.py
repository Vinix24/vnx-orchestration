"""SV-6: the suite cleans up its own tmp_path trees (OI-3364, OI-3267)."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

CONFTEST = '''
import importlib.util
spec = importlib.util.spec_from_file_location("vnx_repo_conftest", {conftest!r})
repo_conftest = importlib.util.module_from_spec(spec)
spec.loader.exec_module(repo_conftest)
restore_writable_tmp = repo_conftest.restore_writable_tmp
'''

CASES = '''
import os
import pytest


def _lock(tree):
    for dirpath, dirnames, filenames in os.walk(tree, topdown=False):
        for name in filenames:
            os.chmod(os.path.join(dirpath, name), 0o400)
        os.chmod(dirpath, 0o500)


def test_passes(tmp_path):
    (tmp_path / "marker.txt").write_text("pass")


def test_fails(tmp_path):
    (tmp_path / "marker.txt").write_text("fail")
    assert False, "kept on purpose"


@pytest.mark.usefixtures("restore_writable_tmp")
def test_readonly_passes(tmp_path):
    (tmp_path / "locked" / "inner").mkdir(parents=True)
    (tmp_path / "locked" / "inner" / "f.txt").write_text("x")
    _lock(tmp_path / "locked")


@pytest.mark.usefixtures("restore_writable_tmp")
def test_readonly_fails(tmp_path):
    (tmp_path / "locked").mkdir()
    (tmp_path / "locked" / "f.txt").write_text("x")
    _lock(tmp_path / "locked")
    assert False, "kept on purpose"
'''


def _session(tmp_path: Path, select: str) -> tuple[Path, subprocess.CompletedProcess]:
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "conftest.py").write_text(CONFTEST.format(conftest=str(ROOT / "tests/conftest.py")))
    (suite / "test_cases.py").write_text(textwrap.dedent(CASES))
    basetemp = tmp_path / "basetemp"
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-c", str(ROOT / "pyproject.toml"), "--rootdir", str(suite),
         "-p", "no:cacheprovider", "--basetemp", str(basetemp), str(suite / "test_cases.py"), "-k", select],
        cwd=suite, capture_output=True, text=True, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    return basetemp, result


def _trees(basetemp: Path) -> list[str]:
    return sorted(p.name for p in basetemp.iterdir()) if basetemp.exists() else []


def test_passing_tree_is_gone_and_failing_tree_is_kept(tmp_path):
    basetemp, result = _session(tmp_path, "test_passes or test_fails")
    assert "1 failed, 1 passed" in result.stdout, result.stdout + result.stderr
    assert any(name.startswith("test_fails") for name in _trees(basetemp)), _trees(basetemp)
    assert not any(name.startswith("test_passes") for name in _trees(basetemp)), _trees(basetemp)


def test_readonly_helper_leaves_a_removable_basetemp(tmp_path):
    basetemp, result = _session(tmp_path, "test_readonly_passes or test_readonly_fails")
    assert "1 failed, 1 passed" in result.stdout, result.stdout + result.stderr
    assert not any("garbage" in name for name in _trees(basetemp)), _trees(basetemp)
    assert not any(name.startswith("test_readonly_passes") for name in _trees(basetemp))
    kept = [name for name in _trees(basetemp) if name.startswith("test_readonly_fails")]
    assert kept, _trees(basetemp)
    shutil.rmtree(basetemp)  # a plain rmtree must work: no read-only directory is left behind
    assert not basetemp.exists()
