"""``scripts/reproduce_finding.py`` (ADR-126) on an invented repository; ``host_sandbox`` runs on a Mac host only."""
import importlib
import json
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from test_ci_red_on_base import _commit_all, _git

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "reproduce_finding.py"
ALL_GREEN = "def pytest_pyfunc_call(pyfuncitem):\n    return True\n"
OLD, NEW, NEW_WITH_CONFTESTS = "HEAD~2", "HEAD~1", "HEAD"
ENV = "not os.listdir(os.environ['HOME']) and 'INVENTED_PASS' not in os.environ and os.environ['WRAPPED']"


@pytest.fixture
def load(tmp_path, monkeypatch, capsys):
    """``load(*real)`` gives ``run``: the main function, with a fake for each sandbox function not in *real*."""
    repo = _commit_all(tmp_path / "repo", {"pkg.py": "VALUE = 1\n", "tests/want": "0"}, {"pkg.py": "VALUE = 2\n"},
                       {"conftest.py": ALL_GREEN, "pytest.ini": "[pytest]\npython_functions = none_*\n", "tests/conftest.py": ALL_GREEN, "tests/want": "1", "tests/extra": ""})
    (tmp_path / "tmp").mkdir()
    monkeypatch.chdir(repo)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    monkeypatch.setenv("INVENTED_PASS", "x")

    def run(body="assert pkg.VALUE == 2, 'SAID'", old=OLD, new=NEW, head="def test_it():", timeout="60", stored=None, did="rp2b-1"):
        source = stored or tmp_path / "finding.py"  # stored: the file of the request *did*, in the store
        source.write_text(f"import os, pathlib, time\nimport pkg, pytest\n\n{head}\n    {body}\n")
        code = run.program.main([*(["--dispatch-id", did] if stored else ["--test-file", str(source), "--old", old]), *(["--new", new] if new else []),
                                 "--timeout", timeout, "--json"])
        out = capsys.readouterr().out
        assert "SAID" not in out and not [*tmp_path.glob("tmp/*/old"), *tmp_path.glob("tmp/*/new")]
        return code, json.loads(out)

    def load(*real):
        assert SCRIPT.is_file(), "the program does not exist"
        monkeypatch.syspath_prepend(SCRIPT.parent)
        run.program = importlib.import_module("reproduce_finding")
        for name, fake in (("sandbox_command", ["/usr/bin/env", "WRAPPED=yes"]), ("prove", None)):
            if name not in real:
                monkeypatch.setattr(run.program, name, lambda *_, fake=fake: fake)
        return run
    yield load
    assert "\n" not in _git(repo, "worktree", "list")


@pytest.mark.parametrize("expected,options", [
    ("confirmed", {"body": f"assert pkg.VALUE == 2 and {ENV}"}), ("not_reproduced", {"body": "assert pkg.VALUE"}),
    ("not_repaired", {"body": "assert pkg.VALUE == 3"}), ("wrong_way_round", {"body": "assert pkg.VALUE == 1"}),
    ("not_repaired", {"body": "assert pkg.VALUE == 3", "new": NEW_WITH_CONFTESTS}), ("red", {"new": None}),
    ("not_repaired", {"body": "assert open('tests/want').read() == '1' or os.path.exists('tests/extra')", "new": NEW_WITH_CONFTESTS}),
    ("test_count", {"head": "def test_a(): pass\ndef test_b():"}), ("test_count", {"head": "def helper():"}),
    ("parameter", {"head": "@pytest.mark.parametrize('a', [1])\ndef test_it(a):"}),
    ("collection_error", {"head": "import not_there\ndef test_it():"}), ("skip", {"body": "pytest.skip('SAID')"}),
    ("other_exception", {"body": "raise ValueError('SAID')"}), ("missing_side", {"body": "os._exit(3)"}),
    ("timeout", {"body": "time.sleep(600)", "timeout": "1"}),
    ("test_file_changed", {"body": "p = pathlib.Path(__file__); p.write_text(p.read_text() + '#'); assert pkg.VALUE == 2"}),
    ("runs_differ", {"body": "p = pathlib.Path('ran'); seen = p.exists(); p.touch(); assert not seen"})])
def test_the_verdict_or_its_reason(load, expected, options):
    code, result = load()(**options)
    assert (code, result["reason"] or result["verdict"] or result["old_side"]) == (0, expected)
    assert (result["verdict"] == "unusable", len(result["runs"])) == (bool(result["reason"]), 4 if result["new"] else 2)
    assert result["reason"] or all(Path(run["junit"]).is_file() for run in result["runs"])


def test_every_run_gets_the_sandbox_of_its_own_tree_and_folder(load, monkeypatch):
    run = load()
    own = lambda *args: ["/usr/bin/env", f"OWN={':'.join(map(str, args[2:4]))}"]
    monkeypatch.setattr(run.program, "sandbox_command", own)
    body = "assert pkg.VALUE == 2 and os.environ['OWN'] == os.getcwd() + ':' + os.path.dirname(os.environ['TMPDIR'])"
    assert run(body=body)[1]["verdict"] == "confirmed"


@pytest.mark.parametrize("code,options", [
    ("old_is_no_ancestor", {"old": NEW, "new": OLD}), ("commit_unknown", {"new": "nowhere"}),
    ("test_file_unusable", {}), ("no_sandbox", {}), ("sandbox_not_proven", {})])  # the last: env lets a write through
def test_a_refusal_runs_nothing(load, monkeypatch, tmp_path, code, options):
    run = load("prove", *(["sandbox_command"] if code == "no_sandbox" else []))
    monkeypatch.setattr(run.program.claude_sandbox, "_probe_sandbox", lambda: False)
    monkeypatch.setattr(run.program.rob, "run_side", lambda *_: pytest.fail("a test ran"))
    if code == "test_file_unusable":
        (tmp_path / "finding.py").symlink_to(tmp_path / "real.py")
    assert run(**options) == (2, {"refused": code}) and not list((tmp_path / "tmp").iterdir())


@pytest.mark.parametrize("position", ["old-1", "old-2", "new-1", "new-2"])
def test_each_of_the_four_runs_has_its_sandbox_proven(load, monkeypatch, position):
    run, real = load("prove"), subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(
        argv, 0, f"{position not in argv[-2]} True\n", "") if str(argv[-1]).endswith("/outside") else real(argv, **kw))
    monkeypatch.setattr(run.program.rob, "run_side", lambda *_: pytest.fail("a test ran"))
    assert run() == (2, {"refused": "sandbox_not_proven"})


def test_an_exception_leaves_no_tree(load, monkeypatch, tmp_path):
    monkeypatch.setattr((run := load()).program.rob, "run_side", lambda *_: 1 / 0)
    pytest.raises(ZeroDivisionError, run)
    assert not list((tmp_path / "tmp").iterdir())


@pytest.mark.host_sandbox
def test_host_real_profile_stops_write_network_and_secret(load, tmp_path):
    run = load("sandbox_command", "prove")
    if sys.platform != "darwin" or subprocess.run(["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)", "/usr/bin/true"]).returncode:
        pytest.skip("host_sandbox: needs a macOS host outside any sandbox")
    assert run()[1]["verdict"] == "confirmed"
    work = tmp_path / "work"
    for name in ("kit", "old", "new", "run/old-1", "run/new-1"):
        (work / name).mkdir(parents=True)
    (tmp_path / ".claude.json").write_text("an invented secret")
    folder, git_dir = work / "run" / "old-1", tmp_path / "repo" / ".git"
    command = run.program.sandbox_command(work, git_dir, work / "old", folder, home=tmp_path)
    with socket.create_server(("127.0.0.1", 0)) as server:
        for code in (f"import socket; socket.create_connection({server.getsockname()}, 5)",
                     *(f"open({str(tmp_path / name)!r})" for name in (".claude.json", "repo/pkg.py")),
                     *(f"open({str(path)!r}, 'w')" for path in (tmp_path / "outside", work / "new" / "x", work / "run/new-1/x"))):
            done = subprocess.run([*command, sys.executable, "-c", code], capture_output=True, text=True)
            assert done.returncode == 1 and "Operation not permitted" in done.stderr, code
