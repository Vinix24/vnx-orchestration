"""review_calibration_run run-one: one isolated run on a stub seat, through the real command."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import review_calibration_run as rcr  # noqa: E402
import review_calibration_set as rcs  # noqa: E402

SCRIPT = ROOT / "scripts" / "review_calibration_run.py"
NAME = "Zorblatt"  # invented private name


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@e.x", "-c", "user.name=t", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


def make_set(repo: Path, added_line: str) -> None:
    git(repo, "init", "-q")
    (repo / "mod.py").write_text("a = 1\n")
    git(repo, "add", "mod.py")
    git(repo, "commit", "-qm", "base")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    (repo / "mod.py").write_text(f"a = 1\n{added_line}\n")
    git(repo, "commit", "-qam", "head")
    cases = [{"id": "C1", "group": "C", "pr": 1, "sha": git(repo, "rev-parse", "HEAD")}]
    vdir = repo / rcs.SET_DIR / "v1"
    vdir.mkdir(parents=True)
    (vdir / "cases.json").write_text(json.dumps(cases))
    (vdir / "lock.json").write_text(json.dumps(rcs.make_lock(1, cases)))
    (vdir.parent / "CURRENT").write_text("v1\n")


@pytest.fixture
def env(tmp_path, monkeypatch):
    names = tmp_path / "names.txt"
    names.write_text(f"{NAME}\n")
    state = tmp_path / "prod" / "state"
    state.mkdir(parents=True)
    monkeypatch.setenv("VNX_PRIVATE_NAMES_FILE", str(names))
    monkeypatch.setenv("VNX_DATA_DIR", str(state.parent))
    monkeypatch.setenv("VNX_DATA_DIR_EXPLICIT", "1")
    monkeypatch.setenv("VNX_STATE_DIR", str(state))
    repo = tmp_path / "repo"
    repo.mkdir()
    return tmp_path, repo, state


def args(env, reply, seat="stub", case="C1"):
    tmp, repo, state = env
    stub = tmp / "reply.json"
    stub.write_text(json.dumps(reply))
    return ["run-one", "--case", case, "--seat", seat, "--repeat", "1", "--root", str(repo),
            "--state-dir", str(state), "--stub-response", str(stub)]


def run(env, reply, **kw):
    return subprocess.run([sys.executable, str(SCRIPT), *args(env, reply, **kw)], capture_output=True, text=True)


def records(state: Path) -> list:
    path = state / "review_calibration" / "runs.ndjson"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def answer(findings, verdict="fail"):
    return "```json\n" + json.dumps({"verdict": verdict, "findings": findings}) + "\n```\n"


def test_completed_run_writes_one_redacted_record_and_nothing_else(env):
    make_set(env[1], "b = 2")
    token = "ghp_" + "a1" * 15
    reply = {"answer": "RAWTEXT\n" + answer([{"severity": "error", "message": f"{NAME} leaks {token}",
                                              "file_path": "mod.py", "line": 2}]),
             "model": "stub-model-1", "tokens": {"input": 10, "output": 3}}
    proc = run(env, reply)
    assert proc.returncode == 0, proc.stderr
    (rec,) = records(env[2])
    assert (rec["outcome"], rec["model"], rec["tokens"]) == ("completed", "stub-model-1", {"input": 10, "output": 3})
    assert len(rec["dataset_digest"]) == 64 and len(rec["gate_prompt_digest"]) == 64
    assert rec["findings"] == [{"severity": "error", "message": "<private> leaks <secret>",
                                "file_path": "mod.py", "line": 2}]
    everything = json.dumps(rec) + proc.stdout + proc.stderr
    assert NAME not in everything and token not in everything and "RAWTEXT" not in everything
    written = [p for p in env[2].parent.rglob("*") if p.is_file()]
    assert sorted(p.relative_to(env[2] / "review_calibration").parts[0] for p in written) == [
        "claims", "claims", "runs.ndjson"]  # the claim and the claims lock


@pytest.mark.parametrize("reply,outcome", [
    ({"error": "timeout"}, "timeout"),
    ({"error": "quota_refused"}, "quota_refused"),
    ({"error": "budget_refused"}, "budget_refused"),
    ({"error": "something new"}, "provider_error"),
    ({}, "empty"),
    ({"answer": "  \n"}, "empty"),
    ({"answer": 5}, "malformed"),
    ({"answer": "looks fine to me"}, "malformed"),
    ({"answer": answer([], verdict="maybe")}, "malformed"),
    ({"answer": '```json\n{"verdict": "pass"}\n```'}, "malformed"),
    ({"answer": answer([{"severity": "error"}])}, "malformed"),
    ({"answer": answer([], verdict="blocked")}, "provider_error"),
])
def test_every_other_answer_has_its_own_outcome_and_no_findings(env, reply, outcome):
    make_set(env[1], "b = 2")
    assert run(env, reply).returncode == 0
    (rec,) = records(env[2])
    assert rec["outcome"] == outcome and "findings" not in rec and "verdict" not in rec


def test_a_raising_call_is_a_provider_error_record(env, monkeypatch, capsys):
    make_set(env[1], "b = 2")

    def boom(*_a, **_k):
        raise RuntimeError("raw provider text")

    monkeypatch.setattr(rcr, "call_seat", boom)
    assert rcr.main(args(env, {})) == 0
    (rec,) = records(env[2])
    assert rec["outcome"] == "provider_error" and "raw provider text" not in json.dumps(rec) + capsys.readouterr().err


def test_seat_sees_only_the_case_commit_with_its_own_data_dir_and_no_remote(env, monkeypatch):
    make_set(env[1], "b = 2")
    git(env[1], "branch", "later")
    git(env[1], "commit", "-q", "--allow-empty", "-m", "later fix")
    git(env[1], "branch", "-f", "later")
    seen = {}

    def spy(seat, prompt, *, cwd, env, stub_response):
        seen.update(log=git(cwd, "log", "--all", "--format=%s"), remote=git(cwd, "remote"), env=env,
                    fetch_head=(cwd / ".git" / "FETCH_HEAD").exists(), prompt=prompt)
        return {"answer": answer([], verdict="pass")}

    monkeypatch.setattr(rcr, "call_seat", spy)
    assert rcr.main(args(env, {})) == 0
    assert seen["log"].splitlines() == ["head", "base"] and seen["remote"] == "" and not seen["fetch_head"]
    assert seen["env"]["VNX_DATA_DIR"] != str(env[2].parent) and seen["env"]["HOME"] != os.environ["HOME"]
    assert "+b = 2" in seen["prompt"] and str(env[1]) not in seen["prompt"]


@pytest.mark.parametrize("line,code", [
    ("_".join(["API", "KEY"]) + "=" + "x" * 12, "secret_in_diff"),
    (f"owner = '{NAME}'", "private_name_in_diff"),
])
def test_case_with_a_guarded_value_is_refused_before_the_call(env, monkeypatch, capsys, line, code):
    make_set(env[1], line)
    monkeypatch.setattr(rcr, "call_seat", lambda *a, **k: pytest.fail("called"))
    assert rcr.main(args(env, {})) == 1
    err = capsys.readouterr().err
    assert code in err and line not in err and NAME not in err and records(env[2]) == []


@pytest.mark.parametrize("broken", ["missing_list", "empty_list", "no_secret_patterns"])
def test_an_unloadable_guard_refuses_before_the_call(env, monkeypatch, capsys, broken):
    make_set(env[1], "b = 2")
    names = env[0] / "names.txt"
    if broken == "missing_list":
        monkeypatch.setenv("VNX_PRIVATE_NAMES_FILE", str(env[0] / "absent.txt"))
    elif broken == "empty_list":
        names.write_text("# none\n")
    else:
        monkeypatch.setitem(sys.modules, "secret_patterns", None)
    monkeypatch.setattr(rcr, "call_seat", lambda *a, **k: pytest.fail("called"))
    assert rcr.main(args(env, {})) == 1
    assert "guard_unavailable" in capsys.readouterr().err and records(env[2]) == []


@pytest.mark.parametrize("seat", ["codex_gate", "claude_gate", "deepseek_gate", "stubborn", "stub/../x"])
def test_a_real_or_unknown_seat_is_refused(env, seat):
    make_set(env[1], "b = 2")
    proc = run(env, {"answer": answer([])}, seat=seat)
    assert proc.returncode == 1 and "seat_not_supported" in proc.stderr
    assert records(env[2]) == []
    with pytest.raises(rcr.Refused):
        rcr.call_seat(seat, "p", cwd=env[1], env={}, stub_response=env[0] / "reply.json")


def test_set_drift_and_unknown_case_are_refused(env):
    make_set(env[1], "b = 2")
    assert "unknown_case" in run(env, {}, case="C").stderr
    cases = env[1] / rcs.SET_DIR / "v1" / "cases.json"
    cases.write_text(cases.read_text().replace('"pr": 1', '"pr": 2'))
    proc = run(env, {})
    assert proc.returncode == 1 and "set_drift" in proc.stderr and records(env[2]) == []


def test_unreadable_stub_response_is_refused(env, capsys):
    make_set(env[1], "b = 2")
    argv = args(env, {})
    (env[0] / "reply.json").write_text("{broken")
    assert rcr.main(argv) == 1
    assert "stub_response_unreadable" in capsys.readouterr().err and records(env[2]) == []


def test_append_survives_short_writes_and_a_torn_tail(tmp_path, monkeypatch):
    path = tmp_path / "runs.ndjson"
    path.write_text('{"torn"')
    real = os.write
    monkeypatch.setattr(rcr.os, "write", lambda fd, data: real(fd, data[:3]))
    rcr.append_record(path, {"a": 1})
    assert path.read_text() == '{"torn"\n{"a": 1}\n'
    with pytest.raises(ValueError):
        rcr.append_record(path, {"a": float("nan")})


def test_failed_append_leaves_the_file_unchanged(tmp_path, monkeypatch):
    path = tmp_path / "runs.ndjson"
    path.write_text('{"a": 0}\n')
    real = os.write
    calls = []

    def flaky(fd, data):
        calls.append(1)
        if len(calls) > 1:
            raise OSError("disk full")
        return real(fd, data[:3])

    monkeypatch.setattr(rcr.os, "write", flaky)
    with pytest.raises(OSError):
        rcr.append_record(path, {"a": 1})
    assert path.read_text() == '{"a": 0}\n'
