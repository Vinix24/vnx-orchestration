"""Tests for tests/env_left_behind.py, each with an inner pytest in a process of its own."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent
SECTION = "environment left behind"
FAKE_VALUE = "sk-" + "ant-" + "Z9" * 20

_CONFTEST = """
import env_left_behind

def pytest_configure(config):
    env_left_behind.register(config)
"""

_LEAKS = """
import os

def test_quiet():
    pass

def test_leaks():
    os.environ["ELB_ADDED"] = {value!r}
    os.environ["ELB_CHANGED"] = {value!r}
    del os.environ["ELB_REMOVED"]

def test_last():
    pass
"""

_NEXT = """
import os

def test_sees_the_environment_from_before():
    assert "ELB_ADDED" not in os.environ
    assert os.environ["ELB_CHANGED"] == "old"
    assert os.environ["ELB_REMOVED"] == "old"
"""

_MODULE_FIXTURE = """
import os
import pytest

@pytest.fixture(scope="module", autouse=True)
def _module_env():
    os.environ["ELB_MODULE"] = "x"
    yield
    {teardown}

def test_one():
    assert os.environ["ELB_MODULE"] == "x"

def test_two(monkeypatch):
    monkeypatch.setenv("ELB_PATCHED", "x")
"""


def _run(root: Path, files: dict[str, str], *args: str, extra: str = "") -> tuple[int, str, list[str]]:
    """Exit code, whole output and the lines of the section."""
    (root / "conftest.py").write_text(_CONFTEST + extra, encoding="utf-8")
    for name, body in files.items():
        (root / name).write_text(body, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(TESTS_DIR), env.get("PYTHONPATH")]))
    env.update(ELB_CHANGED="old", ELB_REMOVED="old")
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir", str(root), *args, str(root)],
        capture_output=True, text=True, cwd=str(root), env=env, timeout=120,
    )
    output = proc.stdout + proc.stderr
    lines, inside = [], False
    for line in proc.stdout.splitlines():
        if line.startswith(("=", "-")) or " passed" in line or " failed" in line:
            inside = SECTION in line
        elif inside:
            lines.append(line)
    return proc.returncode, output, lines


def _line(file: str, name: str, kind: str, test: str) -> str:
    return f"{file}: {name} {kind}, first changed in {file}::{test}"


_LEFT = [
    _line("test_a.py", "ELB_ADDED", "added", "test_leaks"),
    _line("test_a.py", "ELB_CHANGED", "changed", "test_leaks"),
    _line("test_a.py", "ELB_REMOVED", "removed", "test_leaks"),
]
_TWO_FILES = {"test_a.py": _LEAKS.format(value=FAKE_VALUE), "test_b.py": _NEXT}


def test_names_the_test_restores_and_prints_no_value(tmp_path):
    code, output, lines = _run(tmp_path, _TWO_FILES)
    assert (code, lines) == (0, _LEFT), output
    assert FAKE_VALUE not in output


@pytest.mark.parametrize("teardown, expected", [
    ('del os.environ["ELB_MODULE"]', []),
    ("pass", [_line("test_a.py", "ELB_MODULE", "added", "test_one")]),
], ids=["put-back", "left"])
def test_module_fixture_counts_after_it_has_ended(tmp_path, teardown, expected):
    code, output, lines = _run(tmp_path, {"test_a.py": _MODULE_FIXTURE.format(teardown=teardown)})
    assert (code, lines) == (0, expected), output
    assert (SECTION in output) == bool(expected)


@pytest.mark.parametrize("known, code", [(False, 1), (True, 0)])
def test_fails_switch_fails_only_the_file_that_left_it(tmp_path, known, code):
    extra = "\nenv_left_behind.FAILS = True\n"
    if known:
        extra += ("env_left_behind.KNOWN = frozenset(('test_a.py', n) for n in"
                  " ('ELB_ADDED', 'ELB_CHANGED', 'ELB_REMOVED'))\n")
    got, output, _ = _run(tmp_path, _TWO_FILES, "-rE", extra=extra)
    assert got == code, output
    assert "4 passed" in output
    assert ("1 error" in output) is not known
    assert ("ERROR test_a.py::test_last" in output) is not known
    assert "ERROR test_b.py" not in output and FAKE_VALUE not in output


@pytest.mark.parametrize("broken, where", [("_snapshot", "before"), ("_differences", "after")])
def test_a_failure_of_the_plugin_is_a_line_and_fails_no_test(tmp_path, broken, where):
    extra = f"""
env_left_behind.FAILS = True

def _boom(*args):
    raise RuntimeError({FAKE_VALUE!r})

env_left_behind.{broken} = _boom
"""
    code, output, lines = _run(tmp_path, {"test_a.py": "def test_one():\n    pass\n"}, extra=extra)
    assert (code, lines) == (0, [f"plugin error {where} test_a.py::test_one: RuntimeError"]), output
    assert FAKE_VALUE not in output


def test_the_section_is_cut_off_with_a_count(tmp_path):
    body = "import os\n\ndef test_many():\n    os.environ.update({f'ELB_{n:03}': 'x' for n in range(203)})\n"
    code, output, lines = _run(tmp_path, {"test_a.py": body})
    assert (code, len(lines), lines[-1]) == (0, 201, "... and 3 more lines"), output


def test_findings_of_two_xdist_workers_stand_once(tmp_path):
    pytest.importorskip("xdist")
    body = "import os\n\ndef test_leaks():\n    os.environ[{name!r}] = 'x'\n"
    files = {f"test_{n}.py": body.format(name=f"ELB_{n.upper()}") for n in ("a", "b")}
    code, output, lines = _run(tmp_path, files, "-n", "2", "--dist", "loadfile")
    assert code == 0, output
    assert lines == [_line(f"test_{n}.py", f"ELB_{n.upper()}", "added", "test_leaks") for n in ("a", "b")]
