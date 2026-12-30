from __future__ import annotations

import json
import shutil
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "ci"))
import upgrade_from_pypi as up  # noqa: E402

WHEEL = [{"packagetype": "bdist_wheel", "yanked": False}]
ANSWER = {"releases": {
    "1.9.1": WHEEL, "1.10.1": WHEEL, "1.8.0": WHEEL, "1.15.0": WHEEL, "1.16.0": WHEEL, "1.13.0rc1": WHEEL, "1.14.0": [],
    "1.12.0": [{"packagetype": "bdist_wheel", "yanked": True}], "1.11.0": [{"packagetype": "sdist", "yanked": False}]}}


def test_choice_compares_numbers_and_skips_unusable_releases():
    assert up.choose_versions(ANSWER, "1.15.0", 2) == ["1.10.1", "1.9.1"]


@pytest.mark.parametrize("fetched, reason", [
    (OSError("timed out"), "did not answer"), (b"<html>", "did not answer"), (b"[]", "broken answer"),
    (b'{"releases": {"1.0.0": [{"packagetype": "bdist_wheel"}]}}', "broken answer"),
    (json.dumps({"releases": {"1.0.0": WHEEL}}).encode(), "only 1 of 2")])
def test_unusable_pypi_is_exit_2_with_the_reason(tmp_path, capsys, fetched, reason):
    def fetch():
        if isinstance(fetched, Exception):
            raise fetched
        return fetched
    wheel = tmp_path / "vnx_orchestration-1.15.0-py3-none-any.whl"
    wheel.touch()
    assert up.main(["--candidate", str(wheel), "--workdir", str(tmp_path / "w")], fetch=fetch) == 2
    assert reason in capsys.readouterr().out


def doctor(*failing):
    return json.dumps({"checks": [{"name": "a", "status": "PASS"}] + [{"name": n, "status": "FAIL"} for n in failing]})


NOT_FOUND = "Error: agent 'no-such-agent' not found."


def steps(**changed):
    out = {"version": "vnx 1.15.0\n", "doctor": doctor(), "dispatch-load": NOT_FOUND}
    rows = {n: up.Step(n, int(n == "dispatch-load"), 0.1, out.get(n, ""), "") for n in up.OLD_STEPS}
    for name, fields in changed.items():
        rows[name.replace("_", "-")] = rows[name.replace("_", "-")]._replace(**fields)
    return list(rows.values())


@pytest.mark.parametrize("changed, reason", [
    ({"upgrade": {"code": 1}}, "upgrade exited 1"), ({"init": {"code": None}}, "init exited None"),
    ({"version": {"stdout": "vnx 1.15.01\n"}}, "does not name 1.15.0"),
    ({"dispatch_help": {"stderr": "Traceback (most recent call last)"}}, "Traceback"),
    ({"doctor": {"code": 1, "stdout": doctor("x")}}, "doctor check x fails"),
    ({"doctor": {"code": -9, "stdout": ""}}, "no readable JSON (exit -9)"),
    ({"doctor": {"stdout": '{"checks": []}'}}, "no readable JSON"),
    ({"doctor": {"stdout": '{"checks": [{"name": "a"}]}'}}, "no readable JSON"),
    ({"doctor": {"stdout": '{"checks": [{"name": "a", "status": "BAD"}]}'}}, "no readable JSON"),
    ({"version": {"stderr": "VNXDataDirMismatchWarning"}}, "VNXDataDirMismatchWarning"),
    ({"doctor": {"stderr": "could not resolve a project_id"}}, "could not resolve a project_id"),
    ({"dispatch_load": {"code": 0}}, "dispatch-load exited 0"),
    ({"dispatch_load": {"code": 2}}, "dispatch-load exited 2"),
    ({"dispatch_load": {"code": None}}, "dispatch-load exited None"),
    ({"dispatch_load": {"stdout": ""}}, "dispatch-load exited 1"),
    ({"dispatch_load": {"stdout": "Error: agent 'other' not found."}}, "dispatch-load exited 1"),
    ({"dispatch_load": {"stderr": "Traceback (most recent call last)"}}, "Traceback")
] + [({"doctor": {"code": c, "stdout": doctor(*f)}}, f"doctor exited {c} with {len(f)} failing")
     for c, f in ((-9, []), (None, []), (1, []), (0, ["y"]), (2, ["y"]))])
def test_each_failure_names_its_reason(changed, reason):
    reasons, _ = up.judge(steps(**changed), up.OLD_STEPS, "1.15.0", {"y"})
    assert any(reason in text for _, text in reasons), reasons


def test_clean_run_passes_and_a_shared_doctor_failure_is_only_a_note():
    judge = lambda run, control: up.judge(run, up.OLD_STEPS, "1.15.0", control)
    assert judge(steps(), set()) == ([], [])
    run = steps(doctor={"code": 1, "stdout": doctor("x")})
    reasons, notes = judge(run, {"x"})
    assert reasons == [] and "x" in notes[0]
    assert judge(run, None)[0], "an unreadable control excuses nothing"
    assert judge(steps()[:-1], set())[0], "a step that did not run is no pass"
    assert "doctor exited -9" in str(up.judge(steps(doctor={"code": -9}), up.CONTROL_STEPS)), "control world too"


def test_step_runs_in_a_built_environment_and_a_spaced_folder(tmp_path, monkeypatch):
    for name in ("VNX_HOME", "PYTHONPATH", "MADE_UP_TOKEN"):
        monkeypatch.setenv(name, "from-the-caller")
    folder = tmp_path / "with space"
    folder.mkdir()
    vnx = folder / "vnx"
    vnx.write_text('#!/bin/sh\n/usr/bin/env\necho "args $*" >&2\nexit 3\n')
    vnx.chmod(0o755)
    env = up.build_env(folder, folder, str(folder))
    assert sorted(env) == ["HOME", "LANG", "PATH", "TMPDIR"]
    step = up.run_step("version", ["vnx", "--version"], env, folder)
    assert (step.code, step.stderr) == (3, "args --version\n")
    assert f"HOME={folder}\n" in step.stdout and "from-the-caller" not in step.stdout
    missing = up.run_step("init", [str(folder / "none")], env, folder)
    assert missing.code == 127 and missing.stderr


@pytest.mark.parametrize("name", ["init", "doctor"])
@pytest.mark.parametrize("marker", up.BAD_MARKERS)
def test_a_marker_in_the_control_world_is_a_failure(name, marker):
    run = [s for s in steps(**{name: {"stderr": marker}}) if s.name in up.CONTROL_STEPS]
    reasons, _ = up.judge(run, up.CONTROL_STEPS)
    assert reasons == [(name, f"{marker!r} in the output of {name}")]


def sql(path, *statements):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        for statement in statements:
            db.execute(statement)
        db.commit()


def world(root):
    for name in ("home", "project"):
        (root / name).mkdir(parents=True)


def make_store(root):
    world(root)
    path = root / "home" / "with space" / "a.db"
    sql(path, "PRAGMA journal_mode = WAL", "CREATE TABLE t (x TEXT)", "CREATE TABLE empty (x)",
        "CREATE VIRTUAL TABLE words USING fts5(x)", "INSERT INTO words VALUES ('w')", "PRAGMA user_version = 3",
        "INSERT INTO t WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<400) "
        "SELECT hex(zeroblob(100)) FROM n")
    return path


def overwrite_half(path):
    data = path.read_bytes()
    path.write_bytes(data[: len(data) // 2] + b"\xab" * (len(data) - len(data) // 2))


@pytest.mark.parametrize("damage, reason", [
    (overwrite_half, "a.db "),
    (Path.unlink, "is gone after the upgrade"),
    (lambda p: sql(p, "PRAGMA user_version = 2"), "user_version went from 3 down to 2"),
    (lambda p: sql(p, "DROP TABLE t"), "table t with 400 rows is gone"),
    (lambda p: sql(p, "DELETE FROM t WHERE rowid = 1"), "table t went from 400 to 399 rows"),
    (lambda p: p.write_bytes(b"not a database" * 100), "does not open")])
def test_each_damage_to_the_store_gives_a_reason(tmp_path, damage, reason):
    path = make_store(tmp_path)
    before = up.read_store(tmp_path)
    damage(path)
    reasons = up.judge_store(before, up.read_store(tmp_path))
    assert any(reason in text and "home/with space/a.db" in text for _, text in reasons), reasons


def test_a_grown_store_passes_and_reading_leaves_the_file_as_it_was(tmp_path):
    path = make_store(tmp_path)
    with closing(sqlite3.connect(path)) as writer:  # open writer: the new row is only in the -wal file
        writer.execute("INSERT INTO t VALUES ('in the wal')")
        writer.commit()
        data = path.read_bytes()
        before = up.read_store(tmp_path)
        assert before["home/with space/a.db"][1]["t"] == 401 and path.read_bytes() == data
    assert up.judge_store(before, up.read_store(tmp_path)) == []
    sql(path, "CREATE TABLE more (x)", "INSERT INTO t VALUES ('y')", "DROP TABLE empty", "PRAGMA user_version = 4")
    assert up.judge_store(before, up.read_store(tmp_path)) == []


def test_no_file_or_an_unreadable_one_before_the_upgrade_is_a_failure(tmp_path):
    world(tmp_path / "none")
    assert "no SQLite file" in up.judge_store(up.read_store(tmp_path / "none"), {})[0][1]
    path = make_store(tmp_path / "w")
    good = up.read_store(tmp_path / "w")
    path.write_bytes(b"not a database" * 100)
    assert "was unreadable before the upgrade" in up.judge_store(up.read_store(tmp_path / "w"), good)[0][1]


def test_a_folder_that_cannot_be_listed_is_a_failure(tmp_path, monkeypatch):
    def walk(top, onerror):
        onerror(PermissionError(13, "denied", str(top)))
        return []
    monkeypatch.setattr(up.os, "walk", walk)
    reasons = up.judge_store(up.read_store(tmp_path), {})
    assert len(reasons) == 2 and all("folder not listed" in text for _, text in reasons)


@pytest.mark.parametrize("deletes, code", [(True, 1), (False, 0)])
def test_the_trial_compares_the_store_around_the_upgrade(tmp_path, monkeypatch, capsys, deletes, code):
    def run_step(name, argv, env, cwd):
        store = Path(env["HOME"]) / "data"
        if name == "init":
            sql(store / "a.db", "CREATE TABLE t (x)", "INSERT INTO t VALUES (1)")
        if name == "upgrade" and deletes:
            shutil.rmtree(store)
        return next(s for s in steps() if s.name == name)

    monkeypatch.setattr(up, "run_step", run_step)
    assert up.trial(tmp_path / "candidate.whl", "1.15.0", ["1.10.1"], tmp_path / "w") == code
    out = capsys.readouterr().out
    assert f"1.10.1: store: {int(not deletes)} SQLite files compared" in out
    assert ("home/data/a.db is gone" in out) is deletes and "control: OK" in out
