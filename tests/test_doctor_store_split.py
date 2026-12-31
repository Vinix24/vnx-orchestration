"""``store:split`` (OI-3843): a project as ``vnx init`` of 1.15.1 left it, through the real CLI."""
import argparse
import json
import os
import shlex
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PID = "splitproj"


def _cli(env, *argv):
    return subprocess.run([sys.executable, *argv], cwd=env["proj"], env=env["env"],
                          capture_output=True, text=True, timeout=300)


def _row(env):
    out = _cli(env, "-m", "vnx_cli.main", "doctor", "--project-dir", str(env["proj"]), "--json")
    return {c["name"]: c for c in json.loads(out.stdout)["checks"]}["store:split"]


@pytest.fixture
def env(tmp_path):
    home, proj = tmp_path / "home", tmp_path / PID
    home.mkdir()
    proj.mkdir()
    clean = {k: v for k, v in os.environ.items()
             if not k.startswith(("VNX_", "XDG_")) and k not in ("PROJECT_ROOT", "PYTEST_CURRENT_TEST")}
    clean.update(HOME=str(home), PYTHONPATH=f"{ROOT}{os.pathsep}{ROOT / 'scripts' / 'lib'}")
    return {"env": clean, "home": home, "proj": proj, "central": home / ".vnx-data" / PID}


def _as_1_15_1_left_it(env) -> Path:
    """The files a replay of the v1.15.1 ``vnx init`` wrote: no root marker, no coordination DB."""
    local = env["proj"] / ".vnx-data"
    (local / "state").mkdir(parents=True)
    (local / "profiles").mkdir()
    (local / ".vnx-project-id").write_text(PID + "\n")
    (local / "profiles" / "claude-only.env").write_text("VNX_T1_PROVIDER=claude_code\n")
    (local / "state" / "quality_db_init_report.json").write_text("{}\n")
    sqlite3.connect(local / "state" / "quality_intelligence.db").execute(
        "CREATE TABLE t (x TEXT)").connection.close()
    return local


def _stage(env, dispatch_id):
    shell = {} if (env["proj"] / ".vnx-project-id").exists() else {
        "VNX_STATE_DIR": str(env["proj"] / ".vnx-data" / "state")}  # what bin/vnx exports
    brief = env["home"] / "brief.md"
    brief.write_text("Do a thing in scripts/x.py\n")
    done = _cli({**env, "env": {**env["env"], **shell}}, str(ROOT / "scripts/lib/dispatch_bridge.py"), "stage", "--instruction",
                str(brief), "--dispatch-id", dispatch_id, "--role", "backend-developer",
                "--slot", "T1")
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize("case,expected", [
    ("split", "FAIL"), ("no-store", "PASS"), ("reader-files-only", "PASS"), ("pinned", "PASS"),
    ("symlink", "PASS"), ("unreadable", "WARN"), ("both-hold-a-store", "FAIL")])
def test_row_per_case(env, case, expected):
    local = env["proj"] / ".vnx-data"
    if case in ("split", "pinned", "unreadable", "both-hold-a-store"):
        _as_1_15_1_left_it(env)
    if case == "reader-files-only":
        (local / "state").mkdir(parents=True)
        for name in ("cli_invocations.ndjson", "permission_events.lock"):
            (local / "state" / name).touch()
    if case == "pinned":
        env["env"].update(VNX_DATA_DIR=str(local), VNX_DATA_DIR_EXPLICIT="1")
    if case == "symlink":
        (env["central"] / "state").mkdir(parents=True)
        (env["central"] / "state" / "x").write_text("x")
        local.symlink_to(env["central"])
    if case == "unreadable":
        env["env"]["VNX_PROJECT_ID"] = "otherproj"  # disagrees with the store marker
    if case == "both-hold-a-store":
        (env["central"] / "state").mkdir(parents=True)
        (env["central"] / "state" / "t0_receipts.ndjson").write_text("{}\n")

    row = _row(env)

    assert row["status"] == expected, row["detail"]
    assert ("could not measure" in row["detail"]) == (case == "unreadable")
    assert ("--relocate-legacy" in row["detail"]) == (case == "split")
    assert case in ("symlink", "both-hold-a-store") or not env["central"].exists()


@pytest.mark.parametrize("staged_first", [False, True])
def test_the_named_command_ends_the_split(env, staged_first):
    local = _as_1_15_1_left_it(env)
    if staged_first:
        _stage(env, "d-before")
    before = {f.relative_to(local): f.read_bytes() for f in local.rglob("*")
              if f.is_file() and f.suffix != ".db"}
    detail = _row(env)["detail"]
    assert str(local) in detail and str(env["central"].resolve()) in detail
    command = shlex.split(detail.split("end it with: vnx ")[1])
    env["env"]["VNX_DATA_DIR"] = str(local)  # what bin/vnx exports for this project

    done = _cli(env, "-m", "vnx_cli.main", *command)

    assert done.returncode == 0, done.stderr
    del env["env"]["VNX_DATA_DIR"]
    assert _row(env)["status"] == "PASS"
    assert {n: (env["central"] / n).read_bytes() for n in before} == before
    with sqlite3.connect(env["central"] / "state" / "quality_intelligence.db") as conn:
        assert conn.execute("SELECT name FROM sqlite_master WHERE name = 't'").fetchone()
    assert (local / "state" / "quality_intelligence.db").is_file()  # nothing is deleted
    assert (env["proj"] / ".vnx-project-id").read_text().split() == [PID]
    _stage(env, "d-after")
    for dispatch_id in ["d-after"] + ["d-before"] * staged_first:
        door = _cli(env, "-c", "import vnx_paths; print(vnx_paths.resolve_data_root('.'))")
        assert (Path(door.stdout.strip()) / "dispatches/pending" / dispatch_id
                / "dispatch-spec.json").is_file()


def test_init_prints_the_line_once_and_moves_nothing(env, capsys, monkeypatch):
    local = _as_1_15_1_left_it(env)
    monkeypatch.setenv("HOME", str(env["home"]))
    for key in [k for k in os.environ if k.startswith("VNX_")]:
        monkeypatch.delenv(key)
    from vnx_cli.commands import init_cmd

    monkeypatch.setattr(init_cmd, "_install_launchd_agent", lambda *a, **k: False)
    args = argparse.Namespace(project_dir=str(env["proj"]), template="default", force=False)

    assert init_cmd.vnx_init(args) == 0
    assert capsys.readouterr().out.count("store:split") == 1
    assert local.is_dir() and not env["central"].exists()
