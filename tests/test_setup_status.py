"""``vnx setup status``, and the same rows in doctor, the T0 state and the T0 start (ADR-131, O5a part 2)."""
import fcntl
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from test_build_t0_state_operator_inbox import _hook_ctx, bts, env  # noqa: F401
from test_setup_steps import NOW, S, put

REPO = Path(__file__).resolve().parent.parent
ENTRANCES = {"pip": [sys.executable, "-m", "vnx_cli.main"], "bin": ["bash", str(REPO / "bin" / "vnx")]}

CLI = """#!/bin/sh
# Stands in for claude and codex: it answers the probe as the model that was asked for, or fails with the text in `error`.
case $1 in mcp) echo "[]"; exit;; exec|-p) ;; *) exit;; esac
here=$(dirname "$0"); kind=$1; while [ $# -gt 0 ]; do [ "$1" = --model ] && model=$2; shift; done
echo $model >> "$here/calls"; [ -f "$here/error" ] && cat "$here/error" >&2 && exit 1
[ $kind = exec ] && echo '{"type":"item.completed","item":{"type":"agent_message","text":"PINEAPPLE"}}' && echo '{"type":"turn.completed"}' && exit
echo '{"type":"assistant","message":{"model":"'$model'"}}'
echo '{"type":"result","subtype":"success","is_error":false,"result":"PINEAPPLE"}'
"""


def place(tmp_path):
    """An invented project and store, and programs that do nothing: a real setup would reach launchd."""
    project, state = tmp_path / "project", tmp_path / "data" / "state"
    project.mkdir(exist_ok=True), state.mkdir(parents=True, exist_ok=True)
    (project / ".vnx-project-id").write_text("proj\n")
    clean = {key: value for key, value in os.environ.items() if not key.startswith("VNX_")}
    (tmp_path / "bin").mkdir(exist_ok=True)
    for name in "launchctl", "claude", "gh", "npm":
        (tmp_path / "bin" / name).write_text("#!/bin/sh\nexit 0\n"), (tmp_path / "bin" / name).chmod(0o755)
    (tmp_path / "bin" / "claude").write_text(CLI)
    clean.update(HOME=str(tmp_path), VNX_DATA_DIR=str(state.parent), VNX_DATA_DIR_EXPLICIT="1", VNX_PROJECT_ROOT=str(project),
                 PYTHONPATH=str(REPO), PATH=f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}",
                 VNX_TEST_LAUNCHCTL_SHIM=str(tmp_path / "bin" / "launchctl"))
    return project, state, clean


def vnx(tmp_path, entrance, *args):
    """The real command; returns exit code, output and the state folder."""
    project, state, clean = place(tmp_path)
    done = subprocess.run(ENTRANCES[entrance] + list(args), cwd=project, env=clean, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=120)
    return done.returncode, done.stdout, state


def status(tmp_path, entrance, *flags):
    where = ["--project-dir", str(tmp_path / "project")] if entrance == "pip" else []
    return vnx(tmp_path, entrance, "setup", "status", *where, *flags)


@pytest.mark.parametrize("entrance", ENTRANCES)
@pytest.mark.parametrize("lines, says", [
    ("", "Setup has not started. Start it with: vnx setup\n"), ("s1 d1", "No setup step is open."),
    ("f1", "gate: it did not happen (no cause known), since " + NOW.isoformat() + ". Go on with: vnx setup\n"),
    ("u1 u1", "(needs_person), since " + NOW.isoformat() + ". It waits for you. Go on with: vnx setup --retry gate\n"),
    ("s1", "nobody knows whether it happened (run_ended)"), ("running", "gate: it is running now (no cause known), since " + NOW.isoformat() + ". Go on with: vnx setup status\n")])
def test_status(tmp_path, entrance, lines, says):
    (tmp_path / "data" / "state").mkdir(parents=True)
    put(tmp_path / "data" / "state", "s1" if lines == "running" else lines)
    with (tmp_path / "data" / "state" / "setup.lock").open("w") as lock:
        if lines == "running":
            fcntl.flock(lock, fcntl.LOCK_EX)
        code, out, _ = status(tmp_path, entrance)
        assert code == 0 and says in out, out
        shown = json.loads(status(tmp_path, entrance, "--json")[1])
        rows = S.open_steps(tmp_path / "data" / "state", "proj", now=NOW)
    assert shown == {"started": bool(lines), "open_steps": [row._asdict() for row in rows]}
    for row in rows:  # each command is taken; a setup of this project waits for an answer
        assert vnx(tmp_path, entrance, *row.command.split()[1:])[0] == (0 if lines == "running" else 3)


@pytest.mark.parametrize("entrance", ENTRANCES)
def test_an_unreadable_ledger_is_named_and_help_runs_nothing(tmp_path, entrance):
    (tmp_path / "data" / "state").mkdir(parents=True)
    (tmp_path / "data" / "state" / "setup_steps.ndjson").write_text("{\n")
    code, out, state = status(tmp_path, entrance)
    assert code == 1 and "cannot be read (ledger_unreadable: line 1)" in out, out
    assert json.loads(status(tmp_path, entrance, "--json")[1]) == {"error": "ledger_unreadable", "field": "line 1"}
    code, out, _ = status(tmp_path, entrance, "--help")
    assert code == 0 and "usage:" in out and "ledger" not in out
    assert [name for name in os.listdir(state) if name.startswith("setup")] == ["setup_steps.ndjson"]  # no lock made
    assert (state / "setup_steps.ndjson").read_text() == "{\n"


@pytest.mark.parametrize("entrance", ENTRANCES)
def test_the_named_project_counts_and_not_the_folder_of_the_caller(tmp_path, entrance):
    named, here = tmp_path / "named", tmp_path / "here"
    for folder, project in ((named, "proj"), (here, "other")):
        folder.mkdir(), (folder / ".vnx-project-id").write_text(f"{project}\n")
    store = tmp_path / ".vnx-data" / "proj" / "state"
    store.mkdir(parents=True), put(store, "f1")
    clean = {key: value for key, value in os.environ.items() if not key.startswith("VNX_")}
    clean.update(HOME=str(tmp_path), PYTHONPATH=str(REPO), **({"VNX_PROJECT_ROOT": str(named)} if entrance == "bin" else {}))
    where = ["--project-dir", str(named)] if entrance == "pip" else []
    done = subprocess.run([*ENTRANCES[entrance], "setup", "status", *where], cwd=here, env=clean, capture_output=True,
                          text=True, timeout=120)
    assert done.returncode == 0 and "gate: it did not happen" in done.stdout, done.stdout + done.stderr


@pytest.mark.parametrize("lines, verdict, says", [
    ("", "PASS", "no setup step is open"), ("f1", "WARN", f"gate failed (no cause known) since {NOW.isoformat()}: vnx setup"),
    ("{", "FAIL", "ledger_unreadable")])
def test_doctor(tmp_path, lines, verdict, says):
    state = tmp_path / "data" / "state"
    state.mkdir(parents=True)
    if lines == "{":
        (state / "setup_steps.ndjson").write_text("{\n")
    elif lines:
        put(state, lines)
    checks = json.loads(vnx(tmp_path, "pip", "doctor", "--json")[1])["checks"]
    found = [(one["status"], says in one["detail"]) for one in checks if one["name"] == "setup:steps"]
    assert found == [(verdict, True)]


@pytest.mark.parametrize("lines, shown, line", [
    ("", [], ""), ("s1 d1", [], ""), ("f1", ["failed"], "setup: 1 open step(s); see: vnx setup status"),
    ("{", None, "setup: the step ledger cannot be read (SetupRefused); see: vnx setup status")])
def test_the_t0_state_and_its_index(env, lines, shown, line):  # noqa: F811
    state, dispatches = env
    if lines == "{":
        (state / "setup_steps.ndjson").write_text("{\n")
    else:
        put(state, lines, project_id=bts._project_id_for(state))
    doc = bts.build_t0_state(state, dispatches)
    section = doc.get("setup_steps") or {}
    assert section.get("line") == line
    rows = section.get("open_steps")
    assert (rows if rows is None else [row["state"] for row in rows]) == shown
    assert bts._build_t0_index(doc).get("setup_steps") == {"line": line}
    assert bts._build_t0_index({})["setup_steps"]["line"].startswith("setup: not measured")


@pytest.mark.parametrize("line", ["", "setup: 2 open step(s); see: vnx setup status"])
def test_the_start_text(tmp_path, monkeypatch, line):
    index = bts._build_t0_index({"setup_steps": {"line": line}})
    text = _hook_ctx(tmp_path, monkeypatch, lambda state: (state / "t0_index.json").write_text(json.dumps(index)))
    assert [one for one in text.splitlines() if one.startswith("setup:")] == ([line] if line else [])
