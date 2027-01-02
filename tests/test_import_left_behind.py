"""Each test runs an inner pytest. The module is not imported here: on the base code every test fails on an assertion."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from checkout_guard import child_pytest_env

TESTS_DIR = Path(__file__).resolve().parent
SECTION = "imports left behind"
ADVICE = "Ask the copy in a process of its own"
_CONFTEST = "import import_left_behind\ndef pytest_configure(config): import_left_behind.register(config)\n"


def _run(root: Path, files: dict[str, str], *args: str, guard: Path = TESTS_DIR) -> tuple[int, str, list[str]]:
    """Exit code, whole output and the lines of the section, without the advice that closes it."""
    for name, body in {"conftest.py": _CONFTEST, **files}.items():
        (root / name).write_text(body, encoding="utf-8")
    env = child_pytest_env(os.environ) | {"PYTHONDONTWRITEBYTECODE": "1"}
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(guard), env.get("PYTHONPATH")]))
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir", str(root), *args, str(root)],
        capture_output=True, text=True, cwd=str(root), env=env, timeout=120)
    lines, inside = [], False
    for line in proc.stdout.splitlines():
        if line.startswith(("=", "-")) or " passed" in line or " failed" in line:
            inside = SECTION in line
        elif inside:
            lines.append(line)
    assert not lines or (lines[-1].startswith(ADVICE) and proc.stdout.count(ADVICE) == 1), proc.stdout
    return proc.returncode, proc.stdout + proc.stderr, lines[:-1]


def _entry(file: str, path: Path) -> str:
    return f"{file}: sys.path entry {path} left behind"


def _module(file: str, name: str, path: Path) -> str:
    return f"{file}: module {name} from {path} left behind"


_ADDS = "import sys\ndef test_adds(tmp_path):\n    open('where', 'w').write(str(tmp_path))\n    sys.path.insert(0, str(tmp_path))\ndef test_last(): pass\n"
_LOOKS = "import sys\ndef test_the_entry_is_gone(): assert open('where').read() not in sys.path\n"


def test_a_left_entry_is_named_and_is_gone_in_the_next_file(tmp_path):
    code, output, lines = _run(tmp_path, {"test_a.py": _ADDS, "test_b.py": _LOOKS})
    where = Path((tmp_path / "where").read_text())
    assert (code, lines) == (0, [_entry("test_a.py", where)]), output
    assert "3 passed" in output and "monkeypatch.syspath_prepend" in output, output


def test_a_second_copy_of_an_entry_that_was_there_counts(tmp_path):
    first = ("import sys, tempfile\nHELD = tempfile.mkdtemp()\nsys.path.append(HELD)\n"
             "def test_adds():\n    open('where', 'w').write(HELD)\n    sys.path.insert(0, HELD)\n")
    after = "import sys\ndef test_one_copy(): assert sys.path.count(open('where').read()) == 1\n"
    code, output, lines = _run(tmp_path, {"test_a.py": first, "test_b.py": after})
    assert (code, lines) == (0, [_entry("test_a.py", Path((tmp_path / "where").read_text()))]), output
    assert "2 passed" in output, output


_REAL_CASE = """import sys
def test_imports_a_copy(tmp_path):
    (tmp_path / "project_root.py").write_text(
        "import os, sys\\nsys.path.insert(0, os.path.dirname(__file__))\\n")
    open("where", "w").write(str(tmp_path.resolve()))
    sys.path.insert(0, str(tmp_path.resolve()))
    import project_root
    assert project_root.__file__.startswith(str(tmp_path.resolve()))
    sys.path.remove(str(tmp_path.resolve()))
"""


def test_the_next_file_imports_the_module_of_the_checkout_and_not_the_copy(tmp_path):
    library = TESTS_DIR.parent / "scripts" / "lib"
    after = f"""import sys
def test_gets_the_checkout():
    assert 'project_root' not in sys.modules
    assert open('where').read() not in sys.path
    sys.path.insert(0, {str(library)!r})
    import project_root
    assert project_root.__file__ == {str(library / "project_root.py")!r}
"""
    code, output, lines = _run(tmp_path, {"test_a.py": _REAL_CASE, "test_b.py": after})
    where = Path((tmp_path / "where").read_text())
    assert (code, lines) == (0, sorted([_entry("test_a.py", where),
                                        _module("test_a.py", "project_root", where / "project_root.py")])), output
    assert "2 passed" in output, output


_LOAD = """import importlib.util, sys
def load(folder, name):
    (folder / (name + ".py")).write_text("X = 1\\n")
    spec = importlib.util.spec_from_file_location(name, folder / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
"""


def test_a_module_without_an_entry(tmp_path):
    first = _LOAD + "def test_loads(tmp_path):\n    open('where', 'w').write(str(tmp_path))\n    load(tmp_path, 'ilb_alone')\n"
    after = "import sys\ndef test_gone(): assert 'ilb_alone' not in sys.modules\n"
    code, output, lines = _run(tmp_path, {"test_a.py": first, "test_b.py": after})
    where = Path((tmp_path / "where").read_text())
    assert (code, lines) == (0, [_module("test_a.py", "ilb_alone", where / "ilb_alone.py")]), output
    assert "2 passed" in output, output


_CLEAN = _LOAD + """
def test_with_monkeypatch(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setitem(sys.modules, "ilb_patched", None)
    load(tmp_path, "ilb_patched")

def test_by_itself(tmp_path):
    sys.path.insert(0, str(tmp_path))
    load(tmp_path, "ilb_own")
    sys.path.remove(str(tmp_path))
    del sys.modules["ilb_own"]
"""


def test_a_test_that_cleans_up_is_no_finding(tmp_path):
    code, output, lines = _run(tmp_path, {"test_a.py": _CLEAN})
    assert (code, lines) == (0, []) and "2 passed" in output, output


@pytest.mark.parametrize("checkout_is_temporary", [False, True], ids=["checkout", "checkout-in-a-temporary-folder"])
def test_an_entry_into_the_checkout_is_no_finding(tmp_path, checkout_is_temporary):
    guard = TESTS_DIR
    if checkout_is_temporary:
        guard = tmp_path / "checkout" / "tests"
        guard.mkdir(parents=True)
        for name in ("import_left_behind.py", "env_left_behind.py"):
            if (TESTS_DIR / name).exists():
                shutil.copy(TESTS_DIR / name, guard / name)
    (inner := tmp_path / "inner").mkdir()
    body = _LOAD + f"""from pathlib import Path
def test_adds():
    folder = Path({str(guard.parent)!r}) / "ilb_in_checkout"
    sys.path.insert(0, str(folder))
"""
    if checkout_is_temporary:
        body += "    folder.mkdir()\n    load(folder, 'ilb_inside')\n"
    code, output, lines = _run(inner, {"test_a.py": body}, guard=guard)
    assert (code, lines) == (0, []) and "1 passed" in output, output


_WIDE = """import sys, pytest

@pytest.fixture(scope={scope!r})
def wide(tmp_path_factory):
    folder = tmp_path_factory.mktemp("held").resolve()
    (folder / "ilb_wide.py").write_text("X = 1\\n")
    (folder / "ilb_later.py").write_text("X = 1\\n")
    open("where", "w").write(str(folder))
    sys.path.insert(0, str(folder))
    import ilb_wide
    yield
    {teardown}
"""
_CLOSES = "sys.path.remove(str(folder)); sys.modules.pop('ilb_wide'); sys.modules.pop('ilb_later')"
_READS = "def test_reads(wide): import ilb_wide, ilb_later\n"


@pytest.mark.parametrize("scope, args", [("session", ()), ("package", ()), ("session", ("-n", "2"))])
def test_what_an_open_wide_fixture_holds_is_expected(tmp_path, scope, args):
    if args:
        pytest.importorskip("xdist")
    files = {"__init__.py": "", "conftest.py": _CONFTEST + _WIDE.format(scope=scope, teardown=_CLOSES),
             "test_a.py": _READS, "test_b.py": _READS}
    code, output, lines = _run(tmp_path, files, *args)
    assert (code, lines) == (0, []) and "2 passed" in output, output


def test_what_a_wide_fixture_leaves_when_it_closes_is_named(tmp_path):
    files = {"conftest.py": _CONFTEST + _WIDE.format(scope="session", teardown="pass"), "test_a.py": _READS, "test_b.py": _READS}
    code, output, lines = _run(tmp_path, files)
    where = Path((tmp_path / "where").read_text())
    assert code == 0 and _entry("test_a.py", where) in lines, output
    assert _module("test_a.py", "ilb_wide", where / "ilb_wide.py") in lines, output


def test_findings_of_two_workers_arrive(tmp_path):
    pytest.importorskip("xdist")
    body = "import sys\ndef test_adds(tmp_path):\n    sys.path.insert(0, str(tmp_path / {name!r}))\n"
    files = {f"test_{n}.py": body.format(name=f"ilb_{n}") for n in ("a", "b")}
    code, output, lines = _run(tmp_path, files, "-n", "2", "--dist", "loadfile")
    assert code == 0 and [(line.split(":")[0], line.split("/")[-1]) for line in lines] == [
        ("test_a.py", "ilb_a left behind"), ("test_b.py", "ilb_b left behind")], output


@pytest.mark.parametrize("broken", ["_snapshot", "_compare", "_release"])
def test_a_failure_of_the_plugin_is_a_line_in_the_section(tmp_path, broken):
    conftest = _CONFTEST + f"def _boom(*args): raise RuntimeError\nimport_left_behind.ImportLeftBehind.{broken} = _boom\n"
    code, output, lines = _run(tmp_path, {"conftest.py": conftest, "test_a.py": "def test_one(tmp_path): pass\n"})
    assert lines and all(line.startswith("plugin error ") and line.endswith("RuntimeError") for line in lines), output
    assert code == 0, output


def test_the_suite_has_the_guard(request):
    assert request.config.pluginmanager.get_plugin("import_left_behind") is not None
