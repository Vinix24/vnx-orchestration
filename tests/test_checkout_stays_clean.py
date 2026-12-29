"""The checkout guard (tests/checkout_guard.py), run on a small checkout under tmp_path."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

import checkout_guard
import wheel_source_copy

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


def _run(root: Path, body: str, *args: str, conftest: str = "", worker: str | None = None,
         env: dict[str, str] | None = None):
    (root / "tests").mkdir(parents=True, exist_ok=True)
    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (root / "tests" / "conftest.py").write_text(_CONFTEST + conftest, encoding="utf-8")
    (root / "tests" / "test_inner.py").write_text(body, encoding="utf-8")
    if env is None:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_ADDOPTS", "PYTEST_XDIST"))}
    if worker is not None:
        env["PYTEST_XDIST_WORKER"] = worker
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


@pytest.mark.parametrize("write, entry", [
    ("(ATTEST / 'seats.ndjson').open('a').write('two')", ".vnx-attest/seats.ndjson (changed)"),
    ("(ATTEST / 'gates.ndjson').write_text('x')", ".vnx-attest/gates.ndjson"),
])
def test_a_write_in_an_existing_attest_directory_is_named(tmp_path, write, entry):
    (tmp_path / ".vnx-attest").mkdir()
    (tmp_path / ".vnx-attest" / "seats.ndjson").write_text("one")
    result = _run(tmp_path, _HEAD + f"""
ATTEST = ROOT / ".vnx-attest"

def test_writes():
    {write}
""")
    assert result.returncode == 1, result.stdout
    assert "test_writes left new entries" in result.stdout
    assert f": {entry}. Write under tmp_path instead." in result.stdout


def test_reading_attest_and_resizing_a_root_file_are_no_finding(tmp_path):
    (tmp_path / ".vnx-attest").mkdir()
    (tmp_path / ".vnx-attest" / "seats.ndjson").write_text("one")
    (tmp_path / "notes.txt").write_text("one")
    result = _run(tmp_path, _HEAD + """
def test_reads():
    assert (ROOT / ".vnx-attest" / "seats.ndjson").read_text() == "one"
    (ROOT / "notes.txt").write_text("longer than before")
""")
    assert result.returncode == 0, result.stdout
    assert "new entries" not in result.stdout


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
    # The installed xdist gives a worker the variable a child of it inherits.
    seen = "    import os\n    assert os.environ['PYTEST_XDIST_WORKER'].startswith('gw')\n"
    result = _run(tmp_path, _MAKES_DATA_DIR.replace("    pass\n", seen), "-n", "2")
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
        patched.setattr(checkout_guard, "_listdir", _refuse)
        with pytest.raises(PermissionError):
            checkout_guard._listing(tmp_path)


@pytest.mark.parametrize("worker", ["gw0", None, "", "gw", "master"])
def test_only_a_worker_id_turns_the_finding_into_a_warning(tmp_path, worker):
    result = _run(tmp_path, _MAKES_DATA_DIR, worker=worker)
    warned = "WARNING checkout guard (inside an xdist worker, not failed): tests/test_inner.py::test_a"
    assert result.returncode == (0 if worker == "gw0" else 1), result.stdout
    assert (warned in result.stdout) is (worker == "gw0")
    assert ("2 passed, 1 error" in result.stdout) is (worker != "gw0")


def test_child_env_of_a_worker_is_not_failed_on_an_entry_that_appears_meanwhile(tmp_path):
    parent = {**os.environ, "PYTEST_XDIST_WORKER": "gw0", "PYTEST_ADDOPTS": "--no-such-option"}
    result = _run(tmp_path, _MAKES_DATA_DIR, env=checkout_guard.child_pytest_env(parent))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "WARNING checkout guard (inside an xdist worker, not failed)" in result.stdout


@pytest.mark.parametrize("worker", ["gw3", None])
def test_child_env_has_the_worker_id_exactly_when_the_parent_has_it(worker):
    parent = {"PATH": "/bin", "PYTEST_CURRENT_TEST": "x", "PYTEST_XDIST_TESTRUNUID": "u"}
    if worker is not None:
        parent["PYTEST_XDIST_WORKER"] = worker
    expected = {"PATH": "/bin"} if worker is None else {"PATH": "/bin", "PYTEST_XDIST_WORKER": worker}
    assert checkout_guard.child_pytest_env(parent) == expected


def test_patched_path_functions_do_not_reach_the_guard(tmp_path):
    # monkeypatch is set up before the guard here, so the patches outlive its teardown.
    early = "import pytest\n@pytest.fixture(autouse=True)\ndef _a_early(monkeypatch):\n    pass\n"
    result = _run(tmp_path, "import os\n" + _HEAD + """
def test_patches(monkeypatch):
    (ROOT / "left.txt").write_text("x")
    def refuse(*args, **kwargs):
        raise OSError("patched")
    for owner, name in ((Path, "resolve"), (os, "listdir"), (os.path, "join")):
        monkeypatch.setattr(owner, name, refuse)
""", "--junitxml=junit.xml", conftest=early)
    assert ": left.txt. Write under tmp_path instead." in result.stdout, result.stdout
    assert "1 passed, 1 error" in result.stdout and "OSError" not in result.stdout


@pytest.mark.parametrize("wide", [False, True])
def test_copy_takes_an_unadded_folder_only_on_request(tmp_path, monkeypatch, wide):
    source = tmp_path / "source"
    (source / "unadded").mkdir(parents=True)
    (source / "tracked.py").write_text("x")
    (source / "unadded" / "new.py").write_text("x")
    for command in (["init", "-q"], ["add", "tracked.py"]):
        subprocess.run(["git", *command], cwd=source, check=True, capture_output=True)
    monkeypatch.setattr(wheel_source_copy, "REPO_ROOT", source)
    options = {"with_unadded_files": True} if wide else {}
    copy = wheel_source_copy.copy_checkout(tmp_path / "copy", **options)
    assert (copy / "tracked.py").is_file()
    assert (copy / "unadded" / "new.py").is_file() is wide


def test_sizes_skips_a_vanished_entry_only_and_raises_on_an_unreadable_one(tmp_path, monkeypatch):
    (tmp_path / "seats.ndjson").write_text("one")

    def _raise(error):
        def _lstat(path):
            raise error(path)

        return _lstat

    with monkeypatch.context() as patched:
        patched.setattr(checkout_guard, "_lstat", _raise(FileNotFoundError))
        assert checkout_guard._sizes(str(tmp_path)) == {}
        patched.setattr(checkout_guard, "_lstat", _raise(PermissionError))
        with pytest.raises(PermissionError):
            checkout_guard._sizes(str(tmp_path))
