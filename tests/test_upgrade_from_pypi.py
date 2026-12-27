from __future__ import annotations

import json
import sys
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


def steps(**changed):
    out = {"version": "vnx 1.15.0\n", "doctor": doctor(), "dispatch-help": ""}
    rows = {n: up.Step(n, 0, 0.1, out.get(n, ""), "") for n in up.OLD_STEPS}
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
    ({"doctor": {"stderr": "could not resolve a project_id"}}, "could not resolve a project_id")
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
