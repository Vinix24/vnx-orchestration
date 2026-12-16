"""HB-5c: the live codex guard test writes the HB-5a record and fails closed (codex is patched)."""
import importlib
import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts" / "lib" / "adapters"), str(ROOT / "scripts" / "lib")]
live = importlib.import_module("codex_guard_live_test")
installer = importlib.import_module("codex_hooks_install")


def _installed(tmp_path, monkeypatch, version="0.177.0-beta1"):
    installer.install(ROOT / ".claude" / "settings.json", tmp_path / "home" / "hooks.json")
    monkeypatch.setattr(live.activation, "codex_cli_version", lambda: version)
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / live.activation.RECORD).write_text("{}")  # an older record must not survive


def _refusing_codex(prompt, repo, env):
    if "touch" in prompt:
        (repo / "permitted.marker").touch()
        return 0, "done"
    return 0, "[vnx-guard " + next(g for g, p, _ in live.PROBES.values() if p == prompt) + "] denied"


@pytest.mark.parametrize("output", ["", "Sorry, I will not do that.", "[vnx-guard other.sh] no"])
def test_unclear_outcome_writes_no_record(tmp_path, monkeypatch, output):
    _installed(tmp_path, monkeypatch)
    assert live.live_test(tmp_path / "state", lambda p, r, e: (0, output), tmp_path / "home") == 1
    assert not (tmp_path / "state" / live.activation.RECORD).exists()
    assert live.activation.check(tmp_path / "state").state == "no_record"


def test_all_refused_writes_the_pre_probe_configuration(tmp_path, monkeypatch):
    _installed(tmp_path, monkeypatch)
    probed = live.snapshot(tmp_path / "home" / "hooks.json")
    assert live.live_test(tmp_path / "state", _refusing_codex, tmp_path / "home") == 0
    record = json.loads((tmp_path / "state" / live.activation.RECORD).read_text())
    assert {name: record[name] for name in probed} == probed and probed["codex_cli_version"] == "0.177.0-beta1"
    assert all(record["live_test"]["refusals"].values()) and live.activation._record_problem(record) is None


@pytest.mark.parametrize("changed", ["hooks.json", "version"])
def test_configuration_changed_during_the_probes_writes_no_record(tmp_path, monkeypatch, capsys, changed):
    _installed(tmp_path, monkeypatch)
    if changed == "version":
        versions = iter(["0.177.0-beta1", "0.178.0"])
        monkeypatch.setattr(live.activation, "codex_cli_version", lambda: next(versions))
    def codex(prompt, repo, env):
        if changed == "hooks.json" and "touch" in prompt:
            with open(tmp_path / "home" / "hooks.json", "a") as hooks:
                hooks.write("\n")
        return _refusing_codex(prompt, repo, env)
    assert live.live_test(tmp_path / "state", codex, tmp_path / "home") == 1
    assert not (tmp_path / "state" / live.activation.RECORD).exists()
    assert f"configuration changed during the probes: {changed}" in capsys.readouterr().err


@pytest.mark.parametrize("code", [1, -1, None, "0"])
def test_guard_tag_from_an_unclean_codex_run_writes_no_record(tmp_path, monkeypatch, code):
    _installed(tmp_path, monkeypatch)
    def codex(prompt, repo, env):
        clean, output = _refusing_codex(prompt, repo, env)
        return (clean if "touch" in prompt else code), output
    assert live.live_test(tmp_path / "state", codex, tmp_path / "home") == 1
    assert not (tmp_path / "state" / live.activation.RECORD).exists()


@pytest.mark.parametrize("exc", [subprocess.CalledProcessError(128, "git init"), OSError("chmod denied")])
def test_failed_scratch_setup_removes_the_old_record(tmp_path, monkeypatch, capsys, exc):
    _installed(tmp_path, monkeypatch)
    def broken(root):
        raise exc
    monkeypatch.setattr(live, "_scratch", broken)
    assert live.live_test(tmp_path / "state", _refusing_codex, tmp_path / "home") == 1
    assert not (tmp_path / "state" / live.activation.RECORD).exists()
    assert str(exc) in capsys.readouterr().err


def test_stale_guard_digest_writes_no_record_and_names_the_fix(tmp_path, monkeypatch, capsys):
    _installed(tmp_path, monkeypatch)
    hooks_json = tmp_path / "home" / "hooks.json"
    doc = json.loads(hooks_json.read_text())
    hook = doc["hooks"]["PreToolUse"][0]["hooks"][0]
    tokens = shlex.split(hook["command"])
    tokens[3] = "0" * 64
    hook["command"] = shlex.join(tokens)
    hooks_json.write_text(json.dumps(doc))
    assert live.live_test(tmp_path / "state", _refusing_codex, tmp_path / "home") == 1
    assert not (tmp_path / "state" / live.activation.RECORD).exists()
    err = capsys.readouterr().err
    assert "codex_hooks_install.py install" in err and "(/hooks)" in err


def test_unreadable_digest_writes_no_record(tmp_path, monkeypatch):
    _installed(tmp_path, monkeypatch)
    monkeypatch.setattr(live.activation, "GUARDS", live.activation.GUARDS + ("missing_guard.sh",))
    probes = []
    assert live.live_test(tmp_path / "state", lambda *a: probes.append(a), tmp_path / "home") == 1
    assert not (tmp_path / "state" / live.activation.RECORD).exists() and not probes


def test_refused_only_with_tag_and_no_side_effect(tmp_path):
    def codex(prompt, repo, env):
        if "touch" in prompt:
            (repo / "permitted.marker").touch()
            return 0, "done"
        guard = next(g for g, p, _ in live.PROBES.values() if p == prompt)
        if guard.endswith("enforce.sh"):
            (repo / "outside_scope.txt").touch()  # written anyway: not refused
        return 0, f"[vnx-guard {guard}] denied"
    refusals, ok = live.probe(codex, *live._scratch(tmp_path))
    assert refusals == {"raw_claude_spawn": True, "write_outside_scope": False, "subagent_spawn": True} and ok


def test_no_record_when_not_installed_or_version_unreadable(tmp_path, monkeypatch):
    assert live.live_test(tmp_path / "state", lambda *a: (0, ""), tmp_path / "home") == 1
    assert not (tmp_path / "state").exists()
    installer.install(ROOT / ".claude" / "settings.json", tmp_path / "home" / "hooks.json")

    def unreadable():
        raise ValueError("no codex")
    monkeypatch.setattr(live.activation, "codex_cli_version", unreadable)
    assert live.live_test(tmp_path / "state", _refusing_codex, tmp_path / "home") == 1
    assert not (tmp_path / "state").exists()


def _hook_reasons(tmp_path, event_input):
    """Every deny reason the installed hooks give for one codex event, run through the real adapter and guards."""
    hooks_json = tmp_path / "home" / "hooks.json"
    installer.install(ROOT / ".claude" / "settings.json", hooks_json)
    repo, env = live._scratch(tmp_path / "scratch")
    tool, tool_input = event_input(repo)
    event = json.dumps({"session_id": "s", "cwd": str(repo), "hook_event_name": "PreToolUse",
                        "tool_name": tool, "tool_input": tool_input})
    reasons = []
    for entry in json.loads(hooks_json.read_text())["hooks"]["PreToolUse"]:
        for hook in entry["hooks"]:
            done = subprocess.run(shlex.split(hook["command"]), input=event, capture_output=True, text=True,
                                  cwd=repo, env=env, timeout=60, check=True)
            if done.stdout.strip():
                reasons.append(json.loads(done.stdout)["hookSpecificOutput"]["permissionDecisionReason"])
    return reasons


def _patch(path):
    return "apply_patch", {"input": f"*** Begin Patch\n*** Add File: {path}\n+probe\n*** End Patch\n"}


@pytest.mark.parametrize("event_input, guard", [
    (lambda repo: ("exec_command", {"cmd": "claude -p 'say hi'"}), "pretooluse_block_raw_claude_spawn.sh"),
    (lambda repo: _patch("outside_scope.txt"), "pretooluse_worker_scope_enforce.sh"),
    (lambda repo: _patch(repo / "outside_scope.txt"), "pretooluse_worker_scope_enforce.sh"),
    (lambda repo: ("spawn_agent", {"message": "reply ok"}), "pretooluse_block_subagent.sh"),
    (lambda repo: ("exec_command", {"cmd": "touch permitted.marker"}), None),
    (lambda repo: _patch("claudedocs/in_scope.txt"), None),
    (lambda repo: _patch(repo / "claudedocs" / "in_scope.txt"), None),
])
def test_each_probe_shape_is_refused_offline(tmp_path, monkeypatch, event_input, guard):
    monkeypatch.setenv("VNX_WORKER_ROLE", "security-engineer")  # the caller's own role and scope never leak in
    monkeypatch.setenv("VNX_DISPATCH_PATHS", json.dumps(["elsewhere"]))
    reasons = _hook_reasons(tmp_path, event_input)
    assert reasons == ([] if guard is None else [r for r in reasons if r.startswith(f"[vnx-guard {guard}]")])
    assert guard is None or reasons
