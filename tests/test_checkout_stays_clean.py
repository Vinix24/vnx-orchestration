"""The checkout guard (tests/checkout_guard.py), run on a small checkout under tmp_path."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

import checkout_guard

TESTS_DIR = Path(__file__).resolve().parent

_CONFTEST = f"""
import sys
from pathlib import Path
sys.path.insert(0, {str(TESTS_DIR)!r})
import checkout_guard
from checkout_guard import _checkout_stays_clean, pytest_terminal_summary, pytest_testnodedown
checkout_guard.ROOT = Path(__file__).resolve().parent.parent
"""
_HEAD = "from pathlib import Path\nROOT = Path(__file__).resolve().parent.parent\n"
_MAKES_DATA_DIR = _HEAD + """
def test_a_makes():
    (ROOT / ".vnx-data").mkdir()

def test_b_after():
    pass
"""


def _run(root: Path, body: str, *args: str, conftest: str = "") -> subprocess.CompletedProcess:
    (root / "tests").mkdir(parents=True, exist_ok=True)
    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (root / "tests" / "conftest.py").write_text(_CONFTEST + conftest, encoding="utf-8")
    (root / "tests" / "test_inner.py").write_text(body, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_ADDOPTS", "PYTEST_XDIST"))}
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-v", "tests", *args],
        cwd=root, env=env, capture_output=True, text=True, timeout=120,
    )


def test_the_suite_runs_under_the_guard(request):
    assert "_checkout_stays_clean" in request.fixturenames
    assert checkout_guard.ROOT == TESTS_DIR.parent


def test_serial_run_fails_the_maker_by_name_and_only_the_maker(tmp_path):
    result = _run(tmp_path, _MAKES_DATA_DIR)
    assert result.returncode == 1, result.stdout
    assert "test_inner.py::test_a_makes left new entries" in result.stdout
    assert ": .vnx-data. Write under tmp_path instead." in result.stdout
    assert "2 passed, 1 error" in result.stdout
    assert "test_b_after left" not in result.stdout
    assert (tmp_path / ".vnx-data").is_dir(), "the guard removes nothing"


def test_new_entry_inside_a_place_is_found_and_a_deeper_one_is_not(tmp_path):
    (tmp_path / ".vnx-data" / "state").mkdir(parents=True)
    (tmp_path / "build").mkdir()
    result = _run(tmp_path, _HEAD + """
def test_a_inside():
    (ROOT / ".vnx-data" / "locks").mkdir()
    (ROOT / "build" / "bdist").mkdir()

def test_b_deeper():
    (ROOT / ".vnx-data" / "state" / "deep.txt").write_text("x")
    (ROOT / "tests" / "deep.txt").write_text("x")
""")
    assert ": .vnx-data/locks, build/bdist. Write" in result.stdout
    assert "2 passed, 1 error" in result.stdout
    assert (tmp_path / ".vnx-data" / "locks").is_dir() and (tmp_path / "build" / "bdist").is_dir()


@pytest.mark.parametrize("name", [".git", "__pycache__", ".pytest_cache", ".coverage",
                                  ".coverage.host.1", "junit.xml"])
def test_left_out_name_gives_nothing(tmp_path, name):
    result = _run(tmp_path, _HEAD + f"""
def test_makes():
    (ROOT / {name!r}).write_text("x")
""", "--junitxml=junit.xml")
    assert result.returncode == 0, result.stdout
    assert "new entries" not in result.stdout


def test_a_look_alike_of_a_left_out_name_is_found(tmp_path):
    result = _run(tmp_path, _HEAD + """
def test_makes():
    (ROOT / ".coveragerc").write_text("x")
""")
    assert result.returncode == 1
    assert ": .coveragerc. Write" in result.stdout


def test_own_failure_keeps_its_message_and_gets_the_finding(tmp_path):
    result = _run(tmp_path, _HEAD + """
def test_broken():
    (ROOT / "left.txt").write_text("x")
    assert 1 == 2, "own reason"
""")
    assert "AssertionError: own reason" in result.stdout
    assert "test_broken left new entries" in result.stdout
    assert "1 failed, 1 error" in result.stdout


def _assert_collected(result: subprocess.CompletedProcess) -> None:
    assert result.returncode == 0, result.stdout + result.stderr
    assert "2 passed" in result.stdout and "error" not in result.stdout
    assert "worker | test | entry" in result.stdout


def test_xdist_worker_collects_instead_of_failing(tmp_path):
    result = _run(tmp_path, _MAKES_DATA_DIR, conftest="""
import types
ROWS = {}

def pytest_configure(config):
    config.workerinput, config.workeroutput = {"workerid": "gw7"}, ROWS

def pytest_sessionfinish(session):
    node = types.SimpleNamespace(config=session.config, workeroutput=ROWS)
    pytest_testnodedown(node, None)
""")
    _assert_collected(result)
    assert "gw7 | tests/test_inner.py::test_a_makes | .vnx-data" in result.stdout


def test_two_xdist_workers_fail_nothing_and_name_the_finding(tmp_path):
    pytest.importorskip("xdist")
    result = _run(tmp_path, _MAKES_DATA_DIR, "-n", "2")
    _assert_collected(result)
    rows = [line for line in result.stdout.splitlines() if line.startswith("gw")]
    assert any(r.endswith("tests/test_inner.py::test_a_makes | .vnx-data") for r in rows), result.stdout


def test_worker_that_ends_without_output_is_shown(tmp_path):
    result = _run(tmp_path, "def test_one():\n    pass\n", conftest="""
import types

def pytest_sessionfinish(session):
    node = types.SimpleNamespace(config=session.config, gateway=types.SimpleNamespace(id="gw3"))
    pytest_testnodedown(node, "crashed")
""")
    assert "gw3 | (worker ended without output) | unknown" in result.stdout


def test_missing_place_is_none_but_an_unreadable_one_raises(tmp_path, monkeypatch):
    (tmp_path / "file").write_text("x")
    assert checkout_guard._listing(tmp_path / "absent") is None
    assert checkout_guard._listing(tmp_path / "file") is None

    def _refuse(path):
        raise PermissionError(13, "refused", str(path))

    with monkeypatch.context() as patched:
        patched.setattr(checkout_guard.os, "listdir", _refuse)
        with pytest.raises(PermissionError):
            checkout_guard._listing(tmp_path)
