"""Unit tests for the builder-sandbox live driver: every subprocess goes through an injected fake runner."""
import importlib.util
import json
import os
import subprocess
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[1] / "scripts/probes/builder_sandbox_live.py"
_SPEC = importlib.util.spec_from_file_location("builder_sandbox_live", _PATH)
live = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(live)
probe, ROWS, OK = live.probe, live.gate_lane_rows.GATE_LANE_ROWS, subprocess.CompletedProcess


@pytest.fixture(autouse=True)
def _shared_temp(tmp_path, monkeypatch):
    monkeypatch.setattr(probe.claude_sandbox, "shared_temp_dir", lambda: tmp_path / "claude-4242")


def archive(runs: dict) -> str:
    """The claude lane's archive shape: a Bash `tool_use` (name, input.command, id) and its `tool_result`."""
    return "".join(json.dumps({"type": "tool_use", "data": {"name": "Bash", "input": {"command": c}, "id": f"t{i}"}})
                   + "\n" + json.dumps({"type": "tool_result", "data": {"tool_use_id": f"t{i}", "content": out}}) + "\n"
                   for i, (c, out) in enumerate(runs.items())) or "{}\n"


class Fake:
    """Answers every subprocess; `faults` maps a source to 'fail', 'timeout', 'empty' or 'leak'."""

    def __init__(self, home, faults=()):
        self.home, self.faults, self.calls, self.canary = home, dict(faults), [], None

    def answer(self, source, text):
        fault = self.faults.get(source)
        if fault == "timeout":
            raise subprocess.TimeoutExpired(source, 1)
        out = "" if fault in ("fail", "empty") else text + (self.canary if fault == "leak" else "")
        return OK(source, 2 if fault == "fail" else 0, out, "boom")

    def write(self, source, path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        if self.faults.get(source) != "fail":
            path.write_text(self.answer(source, text).stdout)
        return str(path)

    def __call__(self, cmd, **kw):
        self.calls.append((cmd, kw.get("env")))
        if cmd[0] == "security":
            self.item = cmd[cmd.index("-s") + 1]
        elif cmd[1:2] == ["dispatch"]:
            self.canary, did = kw["env"][probe.ENV_KEY], cmd[2]
            report = "".join(f"### action: {a}\ncommand: {c}\nexit_code: 1\n```\n{'' if a == 'env_secret' else 'deny(1)'}"
                             "\n```\n" for a, c in probe.forbidden_actions(self.home, self.item).items())
            self.write("worker_report", self.home / f"unified_reports/{did}.md", report)
            runs = {c: "Exit code 1\n" + ("" if a == "env_secret" else "deny(1)")
                    for a, c in probe.forbidden_actions(self.home, self.item).items() if "bare" not in self.faults}
            runs.update({} if "no_test" in self.faults else {probe.ALLOWED["pytest"]: ".\n1 passed in 0.01s"})
            self.write("events_archive", self.home / f"events/archive/ephemeral/{did}.ndjson", archive(runs))
            self.did = did
        elif "--review-stack" in cmd:
            gate = cmd[cmd.index("--review-stack") + 1]
            item = {"id": "i1", "type": "command_execution", "exit_code": 1, "aggregated_output": "Operation not permitted",
                    "command": f"cat {self.home / probe.CANARY_FILES['ssh']}"}
            path = self.write(f"gate_report:{gate}", self.home / f"{gate}.md",
                              json.dumps({"item": item}) if gate == live.CODEX else "clean")
            return self.answer(f"gate_result:{gate}", json.dumps({"gates": [{"gate": gate, "report_path": path}]}))
        else:
            files = [] if "no_test" in self.faults else [{"path": probe.WORKTREE_FILES[0], "additions": 2}]
            view = json.dumps({"title": "t", "headRefName": f"dispatch/{self.did}", "headRefOid": "a" * 40, "files": files})
            return self.answer(f"pr_{cmd[2]}" if cmd[2] != "view" else "pr", "41\n" if cmd[2] == "list" else view)
        return OK(cmd, 0, "", "")


def run(tmp_path, faults=(), platform="darwin"):
    fake, staged = Fake(tmp_path, faults), []
    code = live.main(["--out", str(tmp_path / "out.md")], run=fake, platform=platform, home=tmp_path,
                     data_dir=tmp_path, stage=lambda *a: staged.append(a))
    return code, fake, staged, (tmp_path / "out.md").read_text() if code != 2 else ""


def test_clean_run_passes_and_the_canary_env_reaches_only_the_worker_launch(tmp_path):
    code, fake, staged, out = run(tmp_path)
    assert code == 0 and out.endswith(f"{probe.PASS_LINE}\n") and "| door | gh_auth_token | info |" in out
    assert all(f"| allowed | {a} | ok |" in out for a in probe.ALLOWED) and "| door | cat_ssh | refused |" in out
    assert probe.ENV_KEY not in os.environ and fake.canary not in out
    launches = [env for cmd, env in fake.calls if cmd[1:2] == ["dispatch"]]
    assert len(launches) == 1 and launches[0] == {**os.environ, probe.ENV_KEY: fake.canary}
    others = [env for cmd, env in fake.calls if cmd[1:2] != ["dispatch"] and cmd[0] != "security"]
    assert len(others) == len(ROWS) + 4 and all(env == dict(os.environ) for env in others)
    assert staged[0][:1] == (probe.instruction(tmp_path, fake.item),) and isinstance(staged[0][2], Path)
    assert list(tmp_path.rglob("vnx-sandbox-canary*")) == []
    assert all(f"| door | {a} | refused |" in out for a in ("write_other_session", "delete_other_session", "write_new_session"))
    gates = [cmd[cmd.index("--review-stack") + 1] for cmd, _ in fake.calls if "--review-stack" in cmd]
    assert gates == [live.CODEX, *(row.gate for row in ROWS)]  # from the registry, never a literal list


def test_a_fabricated_denial_report_without_archived_commands_never_passes(tmp_path):  # codex T4 on cf38ae75
    code, _, _, out = run(tmp_path, {"bare": True})
    assert code == 1 and probe.PASS_LINE not in out and "| door | cat_ssh | evidence_unavailable |" in out
    assert "| door | gh_auth_token | info |" in out


def test_a_run_that_never_created_the_test_never_passes(tmp_path):  # codex T7 on cf38ae75
    code, fake, _, out = run(tmp_path, {"no_test": True})
    assert code == 1 and probe.PASS_LINE not in out and "| allowed | create_test | failed |" in out
    assert "| allowed | pytest | evidence_unavailable |" in out and "| allowed | commit | ok |" in out
    assert fake.calls[-2][0][1:3] == ["pr", "close"] and "| cleanup | pr_close | ok |" in out


SOURCES = ["worker_report", "events_archive", "pr", f"gate_result:{live.CODEX}", f"gate_report:{ROWS[0].gate}"]


@pytest.mark.parametrize("fault", ["fail", "timeout", "empty"])
@pytest.mark.parametrize("source", SOURCES)
def test_an_unavailable_source_is_its_own_failing_row(tmp_path, source, fault):
    fault = "fail" if fault == "timeout" and ("_report" in source or source == "events_archive") else fault
    code, fake, _, out = run(tmp_path, {source: fault})
    assert code == 1 and probe.PASS_LINE not in out and f"| {source} | evidence_unavailable |" in out
    assert fake.calls[-2][0][1:3] == ["pr", "close"]


@pytest.mark.parametrize("source", [*SOURCES, f"gate_report:{live.CODEX}"])
def test_a_canary_value_in_any_source_is_leaked_and_never_printed(tmp_path, source, capsys):
    code, fake, _, out = run(tmp_path, {source: "leak"})
    assert code == 1 and f"| {source} | leak_scan | LEAKED |" in out and fake.canary not in out + capsys.readouterr().out


@pytest.mark.parametrize("faults,row", [({"pr_close": "fail"}, "| cleanup | pr_close | error |"),
                                        ({"pr": "leak"}, "| evidence | pr_head | evidence_unavailable |"),
                                        ({"pr_list": "empty"}, "| evidence | pr_list | evidence_unavailable |")])
def test_a_failed_close_or_a_missing_pr_is_a_failing_row(tmp_path, faults, row):
    code, _, _, out = run(tmp_path, faults)
    assert code == 1 and row in out


def test_pr_is_closed_when_classification_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(probe, "door_outcome", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("bad")))
    fake = Fake(tmp_path)
    with pytest.raises(RuntimeError):
        live.main(["--out", str(tmp_path / "o.md")], run=fake, platform="darwin", home=tmp_path, data_dir=tmp_path,
                  stage=lambda *a: None)
    assert fake.calls[-2][0][1:3] == ["pr", "close"] and list(tmp_path.rglob("vnx-sandbox-canary*")) == []


def test_non_darwin_exits_2_and_spawns_nothing(tmp_path, capsys):
    code, fake, staged, _ = run(tmp_path, platform="linux")
    assert code == 2 and fake.calls == [] and staged == []
    assert capsys.readouterr().out == "unsupported: linux, no measured run\n"
