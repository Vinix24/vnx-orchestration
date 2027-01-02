"""``vnx setup`` through both entrances (ADR-131, O8 part b): the real command, on a project in ``tmp_path``."""
import contextlib
import json
import os
import pty
import re
import subprocess
from types import SimpleNamespace

import pytest

from test_setup_engine import E, GOOD, NOW, SECRET
from test_setup_status import ENTRANCES, place

from vnx_cli.commands import setup_cmd

both = pytest.mark.parametrize("entrance", ENTRANCES)
ANSWERS = [word for name, text in GOOD.items() for line in text.split("\n\n") for word in ("--" + name.replace("_", "-"), line)]
ANSWERS += ["--anthropic", "subscription", "--openai", "not_used"]


def setup(tmp_path, entrance, *args):
    project, _, clean = place(tmp_path)
    return subprocess.run([*ENTRANCES[entrance], "setup", *args], cwd=project, env=clean, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=120)


def files(tmp_path):
    return {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file() and path.suffix not in (".log", ".lock", ".pyc")
            and "cli_invocations" not in path.name and "coverage" not in path.name}


@both
def test_a_missing_answer_then_done_and_once_more(tmp_path, entrance):
    first = setup(tmp_path, entrance)
    assert first.returncode == 3 and re.search("^  --goal .*\n  --done-when .*\n  --kind .*code / business", first.stdout, re.M)
    log = (tmp_path / "data/logs/setup.log").read_text()
    assert "VNX project initialised." in log and "VNX project initialised." not in first.stdout + first.stderr
    done = setup(tmp_path, entrance, *ANSWERS)
    log = (tmp_path / "data/logs/setup.log").read_text()
    for known in "config_runtime: no runtime_coordination.db", "falling back to PRAGMA":
        assert known in log and known not in first.stdout + first.stderr + done.stdout + done.stderr
    assert done.returncode == 0 and "providers: done\norchestrator: done\n" in done.stdout, done.stdout
    assert re.search(r"\[reached\] installed\n.* project-ready\n\[not reached\] plan-ready .*\n  Missing: .* Go on with: .*\n.*\nNot offered: without_github \(not_built\), "
                     r".*\nYour orchestrator has its own folder\..*\n\Z", done.stdout), done.stdout
    project, _, clean = place(tmp_path)
    named = re.findall(r"Go on with: (.*)", done.stdout) + re.findall(r"`(cd .*?)`", done.stdout)
    for command in named:  # with programs that do nothing, so what counts is that it is one command and its folder is there
        assert subprocess.run(["bash", "-c", command], cwd=project, env=clean, timeout=60).returncode == 0, command
    before = files(tmp_path)
    again = setup(tmp_path, entrance)
    assert len(named) == 2 and again.returncode == 0 and ": done" not in again.stdout and files(tmp_path) == before


@both
def test_json_is_one_object_and_a_step_that_fails_twice_waits(tmp_path, entrance):
    bad = ["--json", *ANSWERS, "--goal", SECRET]  # the goal has a second line: a secret
    for code, error in (1, None), (3, None), (3, "needs_person"):
        done = setup(tmp_path, entrance, *bad)
        shown = json.loads(done.stdout)
        assert (done.returncode, shown["error"]) == (code, error) and SECRET not in done.stdout + done.stderr
    assert setup(tmp_path, entrance, "--json", "--retry", "contract", *ANSWERS).returncode == 0
    shown = json.loads(setup(tmp_path, entrance, "--json").stdout)
    assert shown["command"].endswith("T0 && claude") and [one["name"] for one in shown["stages"]] == [*E.readiness.STAGE_CHECKS]


@both
def test_a_wrong_argument_and_a_run_that_holds_the_lock(tmp_path, entrance):
    _, state, _ = place(tmp_path)
    for option, says in setup_cmd._GONE.items():
        done = setup(tmp_path, entrance, option)
        assert (done.returncode, done.stdout, done.stderr) == (2, "", f"{option}: {says}\n")
    for wrong in ["--kind", "x"], ["--goal", ""], ["--kind", "code", "--ends-in", "document"], ["--goal", "Sell", "tea"], ["--openai", f"own_key:{SECRET}"]:
        done = setup(tmp_path, entrance, *wrong)
        assert done.returncode == 2 and not re.search(f"'tea'|{SECRET}", done.stdout + done.stderr) and not [*state.glob("setup*")]
    assert setup(tmp_path, entrance, "--retry", "nope").returncode == 2
    with E.setup_steps.held(state, "proj", face="screen", clock=lambda: NOW):
        done = setup(tmp_path, entrance, *ANSWERS)
    assert done.returncode == 4 and f"screen since {NOW.isoformat()}" in done.stdout


@both
@pytest.mark.parametrize("typed, code", [
    (f"{GOOD['goal']}\none\ntwo\n\nother\ncode\npytest\nlocal_merge\nx\nsubscription\nnot_used\n", 0), (f"{GOOD['goal']}\n\x04", 3)])
def test_a_terminal_answers_each_question(tmp_path, entrance, typed, code):
    ours, theirs = pty.openpty()
    os.write(ours, typed.encode())  # the terminal shows it once, as it does for anything that is typed
    project, _, clean = place(tmp_path)
    run = subprocess.Popen([*ENTRANCES[entrance], "setup"], cwd=project, env=clean, stdin=theirs, stdout=theirs, stderr=theirs)
    os.close(theirs)
    shown = b""
    with contextlib.suppress(OSError):  # Linux says so at the end, macOS gives nothing more
        while more := os.read(ours, 65536):
            shown += more
    os.close(ours)
    shown = shown.decode()
    assert run.wait(120) == code and shown.count(GOOD["goal"]) == 1, shown
    assert (tmp_path / "project/.vnx/project.yml").exists() == (code == 0)
    if code == 0:
        assert E.project_contract.read(tmp_path / "project").done_when == ["one", "two"]
        assert shown.count("(code / business)") == 2 and "(pull_request / local_merge)" in shown  # `other` is asked again


def test_an_error_of_the_engine_is_a_failure_without_its_text(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(E, "run", lambda *_, **__: open(tmp_path / SECRET))
    args = SimpleNamespace(project_dir=tmp_path, json=True, retry=None, **dict.fromkeys(setup_cmd._ANSWERS))
    assert setup_cmd.vnx_setup(args) == 1
    out = capsys.readouterr()
    assert json.loads(out.out)["field"] == "FileNotFoundError" and SECRET not in out.out + out.err
    assert [*setup_cmd._ANSWERS] == [name for row in E._ROW for name in row.names]  # an option for each answer
