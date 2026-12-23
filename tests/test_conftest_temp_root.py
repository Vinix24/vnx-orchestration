"""The temp root of the test run is the one pytest puts ``tmp_path`` in (tests/conftest.py)."""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from conftest import align_temp_root

REPO = Path(__file__).resolve().parents[1]
KEY = "PYTEST_DEBUG_TEMPROOT"


@pytest.fixture
def roots(tmp_path, monkeypatch):
    """A temp dir and a separate pytest temp root, with HOME apart from both."""
    for name in ("temp", "temproot", "home/.vnx-data/inside"):
        (tmp_path / name).mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TMPDIR", str(tmp_path / "temp"))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "temp"))
    return tmp_path


def test_a_separate_pytest_temp_root_becomes_the_temp_dir(roots, monkeypatch):
    monkeypatch.setenv(KEY, str(roots / "temproot"))
    align_temp_root()
    assert tempfile.gettempdir() == os.environ["TMPDIR"] == str((roots / "temproot").resolve())


@pytest.mark.parametrize("value", [None, "", "temproot", "{}/missing", "{}/home", "{}/home/.vnx-data",
                                   "{}/home/.vnx-data/inside", "/"])
def test_an_unusable_temp_root_changes_nothing(roots, monkeypatch, value):
    monkeypatch.chdir(roots)
    if value is None:
        monkeypatch.delenv(KEY, raising=False)
    else:
        monkeypatch.setenv(KEY, value.format(roots))
    align_temp_root()
    assert tempfile.gettempdir() == os.environ["TMPDIR"] == str(roots / "temp")


def test_the_guarded_stores_accept_tmp_path_when_tmpdir_is_elsewhere(tmp_path):
    """The builder sandbox's layout, reproduced anywhere: TMPDIR and the pytest temp root apart."""
    for name in ("temp", "temproot"):
        (tmp_path / name).mkdir()
    env = dict(os.environ, TMPDIR=str(tmp_path / "temp"), **{KEY: str(tmp_path / "temproot")})
    env.pop("PYTEST_ADDOPTS", None)
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
         "tests/test_cli_invocations.py::test_coverage_ok_with_a_readable_ledger",
         "tests/test_future_state_reconciliation.py::TestR64StalenessComputation::test_generated_at_present_in_state"],
        cwd=REPO, env=env, capture_output=True, text=True, timeout=180)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "2 passed" in result.stdout
