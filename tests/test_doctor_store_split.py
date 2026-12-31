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
    asides = list((env["home"] / ".vnx-data").glob(".staging-*/staged-before-relocation"))
    assert len(asides) == staged_first
    for aside in asides:
        assert f"not removed: {aside.resolve()}" in done.stdout
        assert (aside / "dispatches/pending/d-before/dispatch-spec.json").is_file()
    assert ("set aside" in done.stdout) == staged_first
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


def _unimportable(env, tmp_path, *modules):
    """The same environment, on a Python where *modules* cannot be imported.

    A ``None`` in ``sys.modules``, not a fake file: the CLI puts ``scripts/lib`` first on
    ``sys.path`` while it runs, which would get past a file on ``PYTHONPATH``.
    """
    fake = tmp_path / "unimportable"
    fake.mkdir()
    (fake / "sitecustomize.py").write_text(
        "import os, sys\nfrom importlib import machinery, util\n"
        f"sys.modules.update(dict.fromkeys({list(modules)!r}))\n"
        # Homebrew adds its site-packages in a sitecustomize of its own: run that one too.
        "spec = machinery.PathFinder.find_spec('sitecustomize', "
        "[p for p in sys.path if p != os.path.dirname(__file__)])\n"
        "if spec:\n    spec.loader.exec_module(util.module_from_spec(spec))\n")
    path = f"{fake}{os.pathsep}{env['env']['PYTHONPATH']}"
    return {**env, "env": {**env["env"], "PYTHONPATH": path}}


def _doctor_and_init(env):
    proj = str(env["proj"])
    doctor = _cli(env, "-m", "vnx_cli.main", "doctor", "--project-dir", proj, "--json")
    rows = {c["name"]: c for c in json.loads(doctor.stdout)["checks"]}
    return rows, _cli(env, "-m", "vnx_cli.main", "init", "--project-dir", proj)


def test_the_row_needs_no_dispatch_door(env, tmp_path):
    _as_1_15_1_left_it(env)

    rows, init = _doctor_and_init(_unimportable(env, tmp_path, "jsonschema", "envelope_prepare"))

    assert rows["store:split"]["status"] == "FAIL", rows["store:split"]["detail"]
    assert "--relocate-legacy" in rows["store:split"]["detail"]
    assert init.returncode == 0, init.stderr
    assert "FAIL store:split: the store is split" in init.stdout


def test_an_unimportable_measurement_is_a_warning(env, tmp_path):
    _as_1_15_1_left_it(env)
    usual = _row_names(env)

    rows, init = _doctor_and_init(_unimportable(env, tmp_path, "store_split"))

    assert rows["store:split"]["status"] == "WARN"
    assert "could not measure" in rows["store:split"]["detail"]
    assert "import of store_split halted" in rows["store:split"]["detail"]
    assert set(rows) == usual
    assert init.returncode == 0, init.stderr
    assert "WARN store:split: could not measure" in init.stdout


def _row_names(env):
    out = _cli(env, "-m", "vnx_cli.main", "doctor", "--project-dir", str(env["proj"]), "--json")
    return {c["name"] for c in json.loads(out.stdout)["checks"]}


def _snapshot(*roots):
    return {str(p): os.readlink(p) if p.is_symlink() else p.read_bytes() if p.is_file() else None
            for root in roots for p in [root, *root.rglob("*")]}


@pytest.mark.parametrize("case,message", [
    ("foreign-marker", "is marked 'otherproj'"),
    ("differing-bundle", "differs from the same file in the own store"),
    ("symlinked-bundle", "already exists"),
    ("receipt-fails", "ownership receipt"),
    ("marker-fails", "relocation failed")])
def test_a_refused_move_changes_neither_store(env, case, message):
    local = _as_1_15_1_left_it(env)
    bundle = Path("dispatches/pending/d-1/dispatch-spec.json")
    (env["central"] / bundle).parent.mkdir(parents=True)
    (env["central"] / bundle).write_text("central")
    if case == "foreign-marker":
        (env["proj"] / ".vnx-project-id").write_text("otherproj\n")
    if case == "differing-bundle":
        (local / bundle).parent.mkdir(parents=True)
        (local / bundle).write_text("own")
    if case == "symlinked-bundle":
        (env["central"] / bundle).with_name("link").symlink_to(env["home"])
    if case == "receipt-fails":
        (local / "state" / "t0_receipts.ndjson").mkdir()  # the append cannot open a directory
    if case == "marker-fails":
        (env["proj"] / ".vnx-project-id").unlink(missing_ok=True)
        (env["proj"] / ".vnx-project-id").mkdir()  # the last step of the move cannot write it
    before = _snapshot(local, env["central"])

    done = _cli(env, "-m", "vnx_cli.main", "migrate", "--relocate-legacy", "--legacy-path", str(local),
                "--project-id", PID, "--project-dir", str(env["proj"]),
                "--assume-owner", "own store of this project")

    assert done.returncode != 0
    assert message in done.stderr
    assert _snapshot(local, env["central"]) == before
    assert not list((env["home"] / ".vnx-data").glob(".staging-*/staged-before-relocation"))


@pytest.mark.parametrize("staged_first", [True, False])
def test_a_publication_that_fails_leaves_the_central_place_as_it_was(tmp_path, staged_first):
    from vnx_cli.commands import migrate

    staging, target = tmp_path / "staging", tmp_path / "central"
    staging.mkdir()
    if staged_first:
        (target / "dispatches/pending/d-before").mkdir(parents=True)
        (target / "dispatches/pending/d-before/dispatch-spec.json").write_text("before")
    before = _snapshot(tmp_path)

    with pytest.raises(FileNotFoundError):  # the store to publish is not there: the second rename fails
        migrate._swap_in(staging / "store", target)

    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("flag", [None, "0", "1"])
@pytest.mark.parametrize("directory", [None, "", "plain", "link"])
def test_the_stage_dir_is_the_one_of_the_door(tmp_path, monkeypatch, flag, directory):
    import dispatch_cli
    import store_split

    (tmp_path / "plain").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "plain")
    (tmp_path / ".vnx-data").symlink_to(tmp_path / "plain")  # a linked central home
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    for key in ("VNX_PROJECT_ID", "VNX_STATE_DIR", "VNX_DATA_DIR", "VNX_DATA_DIR_EXPLICIT"):
        monkeypatch.delenv(key, raising=False)
    if flag is not None:
        monkeypatch.setenv("VNX_DATA_DIR_EXPLICIT", flag)
    if directory is not None:
        monkeypatch.setenv("VNX_DATA_DIR", str(tmp_path / directory) if directory else "")

    assert store_split._stage_dir(PID) == dispatch_cli._resolve_data_dir(PID)
