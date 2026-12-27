"""ER1: the early round (scripts/ci/early_round.py)."""
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "ci"))
import early_round as er  # noqa: E402

FILES = {
    "scripts/lib/widget.py": "X = 1\n",
    "tests/walker.py": "import os\nLIST = list(os.walk('.'))\n",
    "tests/test_zz_touched.py": "def test_t():\n    assert False\n",
    "tests/test_widget.py": "import time\ndef test_w():\n    time.sleep(60)\n",
    "tests/test_scan.py": "from pathlib import Path\ndef test_s():\n    list(Path('.').rglob('*.py'))\n",
    "tests/test_helper.py": "import walker\n",
    "tests/test_tmp.py": "def test_x(tmp_path):\n    list(tmp_path.rglob('*.py'))\n",
    "tests/test_imports.py": "import widget\ndef test_i():\n    pass\n",
    "pytest.ini": "[pytest]\npythonpath = scripts/lib\n",
}
TIMES = {"zz_touched": 90, "widget": 40, "scan": 30, "helper": 5, "imports": 1}


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                   check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    for name, text in FILES.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "base")
    git(root, "tag", "base")
    for name in ("scripts/lib/widget.py", "tests/test_zz_touched.py"):
        (root / name).write_text(FILES[name] + "# changed\n")
    git(root, "commit", "-qam", "change")
    args = tmp_path / "args"
    args.mkdir()
    er.shadow._write_vector(args / "parallel.args", ["-q", f"{root}/tests", "-p", "no:cacheprovider", "-n", "2",
                                                    "--dist", "loadfile", "--no-loadscope-reorder"])
    cases = "".join(f'<testcase classname="tests.test_{n}" name="t" time="{s}"/>' for n, s in TIMES.items())
    (tmp_path / "times.xml").write_text(f"<testsuite>{cases}</testsuite>")
    (tmp_path / "source.json").write_text(f'{{"run_id": 7, "junit": ["{tmp_path}/times.xml"], "reason": null}}')
    return root


def plan(repo, *extra, base="base"):
    return er.main(["plan", "--repo", str(repo), "--base", base, "--args-dir", str(repo.parent / "args"), *extra])


def vector(repo):
    return er.shadow._read_vector(repo.parent / "args" / "parallel.args")


def chosen(repo):
    return [Path(a).name[5:-3] for a in vector(repo) if a.endswith(".py")]


def test_order_cap_and_vector(repo, capsys):
    assert plan(repo, "--source", str(repo.parent / "source.json")) == 0
    assert chosen(repo) == ["zz_touched", "widget", "helper", "scan", "imports"]
    assert [vector(repo)[0], *vector(repo)[6:]] == ["-q", "-p", "no:cacheprovider", "-n", "2", "--dist",
                                                   "loadfile", "--no-loadscope-reorder", "--maxfail=1",
                                                   "-pearly_stop"]
    assert er.WORDS in capsys.readouterr().out


@pytest.mark.parametrize("cap,taken", [("50", ["zz_touched"]), ("100", ["zz_touched", "helper", "imports"])])
def test_cap(repo, capsys, cap, taken):
    assert plan(repo, "--source", str(repo.parent / "source.json"), "--cap-seconds", cap) == 0
    assert chosen(repo) == taken
    assert "tests/test_widget.py" in capsys.readouterr().out


def test_excluded_and_serial_are_left_out(repo, capsys):
    (repo / "scripts/ci").mkdir()
    (repo / "scripts/ci/test_exclusions.txt").write_text("tests/test_scan.py  # red\n")
    (repo / "scripts/ci/serial_tests.txt").write_text("tests/test_helper.py::t  # slow\n")
    assert plan(repo) == 0
    assert sorted(chosen(repo)) == ["imports", "widget", "zz_touched"]
    out = capsys.readouterr().out
    assert "tests/test_helper.py, tests/test_scan.py" in out and "no duration source" in out


@pytest.mark.parametrize("reason", ["diff_unreadable", "nothing_touched", "nothing_selected",
                                    "args_unreadable", "source_unreadable"])
def test_plan_not_run(repo, capsys, reason):
    base = {"diff_unreadable": "nope", "nothing_touched": "HEAD"}.get(reason, "base")
    extra = ["--source", str(repo.parent / "missing.json")] if reason == "source_unreadable" else []
    if reason == "args_unreadable":
        er.shadow._write_vector(repo.parent / "args" / "parallel.args", ["-q"])
    if reason == "nothing_selected":
        (repo / "scripts/ci").mkdir()
        every = "".join(f"tests/{p.name}  # x\n" for p in (repo / "tests").glob("test_*.py"))
        (repo / "scripts/ci/test_exclusions.txt").write_text(every)
    assert plan(repo, *extra, base=base) == 2
    assert capsys.readouterr().out == f"early_round: not_run:{reason}\n"
    assert not (repo.parent / "args" / "parallel.args").exists()


def test_an_unreadable_helper_counts_as_searching(repo):
    (repo / "tests" / "walker.py").write_bytes(b"\xff")
    assert er.source_searchers(repo, ["tests/test_helper.py"]) == {"tests/test_helper.py"}


def test_git_text_is_never_shown(repo, tmp_path, monkeypatch, capfd):
    fake = tmp_path / "bin" / "git"
    fake.parent.mkdir()
    fake.write_text("#!/bin/sh\necho 'fatal: https://u:hunter2@host' >&2\nexit 128\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")
    assert plan(repo, "--summary", str(tmp_path / "s.md")) == 2
    seen = capfd.readouterr()
    assert "hunter2" not in seen.out + seen.err + (tmp_path / "s.md").read_text()


def test_real_pytest_stops_at_the_first_failure(repo):
    assert plan(repo, "--source", str(repo.parent / "source.json")) == 0
    args = vector(repo)
    if importlib.util.find_spec("xdist") is None:
        at = args.index("-n")
        args = [a for a in args[:at] + args[at + 4:] if a != "--no-loadscope-reorder"]
    env = {**os.environ, "PYTHONPATH": str(Path(er.__file__).parent)}
    env.pop("PYTEST_XDIST_WORKER", None)  # this test may itself run in a worker; its child is a controller
    done = subprocess.run([sys.executable, "-m", "pytest", *args, "--junitxml=j.xml"], cwd=repo, env=env,
                          capture_output=True, text=True, timeout=50)
    xml = (repo / "j.xml").read_text()
    assert done.returncode == 1, done.stdout + done.stderr
    assert 'classname="tests.test_zz_touched" name="test_t"' in xml and "<failure" in xml
    assert 'name="test_w"' not in xml
