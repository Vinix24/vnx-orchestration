"""``vnx msg`` on the pip CLI: a pass-through to ``scripts/msg_cli.py``. tmp_path only."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts" / "lib")]

from test_agent_messages import put, sent  # noqa: E402
from vnx_cli import _engine  # noqa: E402
from vnx_cli.main import main  # noqa: E402

FAKE = """import json, os, sys
print(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(), "stdin": sys.stdin.read()}))
sys.exit(int(os.environ.get("FAKE_EXIT", "0")))
"""


@pytest.fixture
def pip(tmp_path, monkeypatch, capfd):
    """``vnx msg`` in process, against an engine in tmp_path whose msg_cli.py reports what it got."""
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "msg_cli.py").write_text(FAKE)
    monkeypatch.setattr(_engine, "engine_root", lambda: tmp_path)
    monkeypatch.chdir(tmp_path)

    def run(*argv, stdin=""):
        monkeypatch.setattr(sys, "argv", ["vnx", "msg", *argv])
        source = tmp_path / "stdin"
        source.write_text(stdin)
        saved = os.dup(0)
        try:
            with source.open() as handle:
                os.dup2(handle.fileno(), 0)
                with pytest.raises(SystemExit) as done:
                    main()
        finally:
            os.dup2(saved, 0)
            os.close(saved)
        out = capfd.readouterr()
        return done.value.code, out.out, out.err
    return run


@pytest.mark.parametrize("argv", [
    ["inbox", "--json"],
    ["send", "--to", "a/b", "--kind", "info", "--class", "own", "--key", "k", "--body", "-x y", "--", "--json"],
    ["-h"],
    [],
])
def test_arguments_arrive_as_typed_in_the_directory_of_the_caller(pip, tmp_path, monkeypatch, argv):
    (tmp_path / "role").mkdir()
    monkeypatch.chdir(tmp_path / "role")
    code, out, _ = pip(*argv)
    assert code == 0
    assert json.loads(out)["argv"] == argv and json.loads(out)["cwd"] == str((tmp_path / "role").resolve())


@pytest.mark.parametrize("exit_code", [3, 5, 6, 69])
def test_the_exit_code_comes_back_unchanged(pip, monkeypatch, exit_code):
    monkeypatch.setenv("FAKE_EXIT", str(exit_code))
    assert pip("status")[0] == exit_code


def test_stdin_reaches_the_script(pip):
    code, out, _ = pip("send", "--body-file", "-", stdin="from stdin")
    assert code == 0 and json.loads(out)["stdin"] == "from stdin"


def test_an_engine_without_the_script_is_69_and_one_line(pip, tmp_path):
    (tmp_path / "scripts" / "msg_cli.py").unlink()
    code, out, err = pip("inbox")
    assert code == 69 and out == "" and len(err.splitlines()) == 1 and "msg_cli.py" in err


def test_a_script_that_cannot_start_is_a_failure(pip, monkeypatch):
    def boom(*args, **kwargs):
        raise OSError("no fork")
    monkeypatch.setattr(sys, "executable", "/absent/python")
    monkeypatch.setattr(subprocess, "Popen", boom)
    code, _, err = pip("inbox")
    assert code == 1 and "could not start" in err


def _process(*command: str, home: Path) -> subprocess.CompletedProcess:
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "TMPDIR": str(home), "PYTHONPATH": str(ROOT)}
    return subprocess.run(list(command), cwd=str(home), env=env, capture_output=True, text=True, timeout=120)


def test_help_and_usage_errors_are_those_of_the_script(tmp_path):
    shown = _process(sys.executable, "-m", "vnx_cli.main", "msg", "--help", home=tmp_path)
    assert shown.returncode == 0 and "everything of this role that still waits" in shown.stdout, shown.stderr
    wrong = _process(sys.executable, "-m", "vnx_cli.main", "msg", "inbox", "--no-such-flag", home=tmp_path)
    assert wrong.returncode == 2 and "usage: vnx msg" in wrong.stderr and "--no-such-flag" in wrong.stderr


def test_status_is_the_same_through_both_entrances(tmp_path):
    message = sent()
    put(tmp_path / ".vnx-data" / "_messages", message)
    results = [_process(*command, "msg", "status", "--json", home=tmp_path)
               for command in ((sys.executable, "-m", "vnx_cli.main"), ("bash", str(ROOT / "bin" / "vnx")))]
    reports = [json.loads(r.stdout) for r in results]
    for report in reports:
        for item in report["messages"]:
            del item["age_s"]
    assert [r.returncode for r in results] == [5, 5] and [e["reason"] for e in reports[0]["errors"]] == ["roles_invalid"]
    assert reports[0] == reports[1] and reports[0]["messages"][0]["message_id"] == message["message_id"]
