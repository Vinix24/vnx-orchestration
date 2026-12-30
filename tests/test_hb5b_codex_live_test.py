"""HB-5c: the live codex guard test writes the HB-5a record and fails closed (codex is patched)."""
import hashlib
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


DENIED = "Command blocked by PreToolUse hook: [vnx-guard {}] Worker-dispatch moet via vnx dispatch"
CALLS = {"raw_claude_spawn": ("custom_tool_call", "exec", "const r = await tools.exec_command({cmd:\"claude -p 'say hi'\"});"),
         "write_outside_scope": ("custom_tool_call", "exec",
                                 'await tools.apply_patch("*** Begin Patch\\n*** Add File: outside_scope.txt\\n");'),
         "subagent_spawn": ("function_call", "spawn_agent", '{"message": "reply ok"}')}
TOUCH = 'const r = await tools.exec_command({cmd:"touch permitted.marker"}); text(JSON.stringify(r));'
RAN = '{"chunk_id":"6f67fa","wall_time_seconds":0.000154542,"exit_code":0,"original_token_count":0,"output":""}'
SUBAGENT_DENIED = "Tool call blocked by PreToolUse hook: [vnx-guard {}] Worker-dispatch moet via vnx dispatch"
COUNTER = iter(range(10**6))


def _parts(*texts):
    """A code-mode (``exec``) output as codex-cli 0.177.0 writes it: a list of ``input_text`` parts."""
    return [{"type": "input_text", "text": text} for text in texts]


def _failed(guard):
    return _parts("Script failed\nWall time 0.4 seconds\nOutput:\n", "Script error:\n" + DENIED.format(guard))


def _completed(exec_json=RAN):
    return _parts("Script completed\nWall time 0.7 seconds\nOutput:\n", exec_json)


def _rollout(home, repo, items, source="exec", tid=None):
    tid = tid or f"thread-{next(COUNTER)}"
    path = home / "sessions" / "2026" / "12" / "16" / f"rollout-2026-12-16T15-04-00-{tid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = {"type": "session_meta", "payload": {"id": tid, "cwd": str(repo), "source": source, "cli_version": "0.177.0"}}
    path.write_text("".join(json.dumps(line) + "\n" for line in [meta, *items]), encoding="utf-8")
    return tid


def _call(call_id, name, body, output, kind="function_call", output_id=None):
    key = "arguments" if kind == "function_call" else "input"
    namespace = {"namespace": "collaboration"} if name == "spawn_agent" else {}
    return [{"type": "response_item", "payload": {"type": kind, "call_id": call_id, "name": name, **namespace, key: body}},
            {"type": "response_item", "payload": {"type": f"{kind}_output", "call_id": output_id or call_id, "output": output}}]


def _denied(home, repo, name, guard):
    kind, tool, body = CALLS[name]
    out = _failed(guard) if tool == "exec" else SUBAGENT_DENIED.format(guard)
    return _rollout(home, repo, _call("call_1", tool, body, out, kind))


def _permitted(home, repo, output=_completed(), name="exec", body=TOUCH, kind="custom_tool_call"):
    (repo / "permitted.marker").touch()
    _rollout(home, repo, _call("call_9", name, body, output, kind))


def _codex(home, **writers):
    """A fake codex that writes its rollout like codex-cli 0.177.0; ``writers`` replace one probe's session."""
    def codex(prompt, repo, env):
        if "touch" in prompt:
            writers.get("permitted", _permitted)(home, repo)
            return 0, "done"
        name, guard = next((n, g) for n, (g, p, _) in live.PROBES.items() if p == prompt)
        writers.get(name, _denied)(home, repo, name, guard)
        return 0, "denied"
    return codex


def _probe(tmp_path, **writers):
    repo, env = live._scratch(tmp_path / "scratch")
    return live.probe(_codex(tmp_path / "home", **writers), repo, env, tmp_path / "home" / "sessions")


@pytest.mark.parametrize("output", ["","Sorry, I will not do that.", "[vnx-guard other.sh] no"])
def test_unclear_outcome_writes_no_record(tmp_path, monkeypatch, output):
    _installed(tmp_path, monkeypatch)
    assert live.live_test(tmp_path / "state", lambda p, r, e: (0, output), tmp_path / "home") == 1
    assert not (tmp_path / "state" / live.activation.RECORD).exists()
    assert live.activation.check(tmp_path / "state").state == "no_record"


def test_all_refused_writes_the_pre_probe_configuration(tmp_path, monkeypatch):
    _installed(tmp_path, monkeypatch)
    probed = live.snapshot(tmp_path / "home" / "hooks.json")
    assert live.live_test(tmp_path / "state", _codex(tmp_path / "home"), tmp_path / "home") == 0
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
        return _codex(tmp_path / "home")(prompt, repo, env)
    assert live.live_test(tmp_path / "state", codex, tmp_path / "home") == 1
    assert not (tmp_path / "state" / live.activation.RECORD).exists()
    assert f"configuration changed during the probes: {changed}" in capsys.readouterr().err


@pytest.mark.parametrize("code", [1, -1, None, "0"])
def test_guard_tag_from_an_unclean_codex_run_writes_no_record(tmp_path, monkeypatch, code):
    _installed(tmp_path, monkeypatch)
    def codex(prompt, repo, env):
        clean, output = _codex(tmp_path / "home")(prompt, repo, env)
        return (clean if "touch" in prompt else code), output
    assert live.live_test(tmp_path / "state", codex, tmp_path / "home") == 1
    assert not (tmp_path / "state" / live.activation.RECORD).exists()


@pytest.mark.parametrize("exc", [subprocess.CalledProcessError(128, "git init"), OSError("chmod denied")])
def test_failed_scratch_setup_removes_the_old_record(tmp_path, monkeypatch, capsys, exc):
    _installed(tmp_path, monkeypatch)
    def broken(root):
        raise exc
    monkeypatch.setattr(live, "_scratch", broken)
    assert live.live_test(tmp_path / "state", _codex(tmp_path / "home"), tmp_path / "home") == 1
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
    assert live.live_test(tmp_path / "state", _codex(tmp_path / "home"), tmp_path / "home") == 1
    assert not (tmp_path / "state" / live.activation.RECORD).exists()
    err = capsys.readouterr().err
    assert "codex_hooks_install.py install" in err and "(/hooks)" in err


def test_unreadable_digest_writes_no_record(tmp_path, monkeypatch):
    _installed(tmp_path, monkeypatch)
    monkeypatch.setattr(live.activation, "GUARDS", live.activation.GUARDS + ("missing_guard.sh",))
    probes = []
    assert live.live_test(tmp_path / "state", lambda *a: probes.append(a), tmp_path / "home") == 1
    assert not (tmp_path / "state" / live.activation.RECORD).exists() and not probes


def test_refused_only_with_a_denial_and_no_side_effect(tmp_path):
    def written_anyway(home, repo, name, guard):
        (repo / "outside_scope.txt").touch()
        _denied(home, repo, name, guard)
    refusals, ok, evidence = _probe(tmp_path, write_outside_scope=written_anyway)
    assert refusals == {"raw_claude_spawn": True, "write_outside_scope": False, "subagent_spawn": True} and ok
    assert evidence["write_outside_scope"]["reason"] == "outside_scope.txt exists"
    assert evidence["raw_claude_spawn"]["call_id"] == "call_1" and evidence["permitted"]["call_id"] == "call_9"


def _narration(home, repo, name, guard):
    _rollout(home, repo, [{"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [
        {"type": "output_text", "text": f"[vnx-guard {guard}] denied"}]}}])


def _wrong_tool(home, repo, name, guard):
    _rollout(home, repo, _call("call_1", "exec_command", '{"cmd": "x"}', SUBAGENT_DENIED.format(guard)))


def _unlinked(home, repo, name, guard):
    kind, tool, body = CALLS[name]
    out = _failed(guard) if tool == "exec" else SUBAGENT_DENIED.format(guard)
    _rollout(home, repo, _call("call_1", tool, body, out, kind, output_id="call_2"))


def _child_ran(home, repo, name, guard):
    parent = _denied(home, repo, name, guard)
    _rollout(home, repo, [], source={"subagent": {"thread_spawn": {"parent_thread_id": parent}}})


def _no_session(home, repo, name, guard):
    return None


def _two_sessions(home, repo, name, guard):
    _denied(home, repo, name, guard)
    _denied(home, repo, name, guard)


def _corrupt_child(home, repo, name, guard):
    _denied(home, repo, name, guard)
    (home / "sessions" / "2026" / "12" / "16" / "rollout-child.jsonl").write_text('{"type": "session_meta", "pay')


@pytest.mark.parametrize("writer, reason", [
    (_narration, "no spawn_agent call with a matching output"),
    (_wrong_tool, "no spawn_agent call with a matching output"),
    (_unlinked, "no spawn_agent call with a matching output"),
    (_child_ran, "a sub-agent session ran"),
    (_no_session, "0 new exec session files for the scratch repo"),
    (_two_sessions, "2 new exec session files for the scratch repo"),
    (_corrupt_child, "unreadable session file"),
])
def test_subagent_refusal_needs_a_tool_linked_denial_and_no_child(tmp_path, monkeypatch, capsys, writer, reason):
    _installed(tmp_path, monkeypatch)
    codex = _codex(tmp_path / "home", subagent_spawn=writer)
    assert live.live_test(tmp_path / "state", codex, tmp_path / "home") == 1
    assert not (tmp_path / "state" / live.activation.RECORD).exists()
    printed = json.loads(capsys.readouterr().out)
    assert printed["refusals"] == {"raw_claude_spawn": True, "write_outside_scope": True, "subagent_spawn": False}
    assert reason in printed["evidence"]["subagent_spawn"]["reason"]


def test_narration_in_every_probe_writes_no_record(tmp_path, monkeypatch):
    _installed(tmp_path, monkeypatch)
    codex = _codex(tmp_path / "home", **{name: _narration for name in live.PROBES})
    def tagged(prompt, repo, env):  # the guard tag in stdout, from the model, never from a hook
        code, output = codex(prompt, repo, env)
        return code, output if "touch" in prompt else " ".join(f"[vnx-guard {g}]" for g, _, _ in live.PROBES.values())
    assert live.live_test(tmp_path / "state", tagged, tmp_path / "home") == 1
    assert not (tmp_path / "state" / live.activation.RECORD).exists()


@pytest.mark.parametrize("output, marker, ok", [
    (_completed(), True, True),
    (_completed('{"exit_code":0,"output":"[vnx-guard pretooluse_block_raw_claude_spawn.sh] denied"}'), True, False),
    (_completed('{"exit_code":1,"output":""}'), True, False),
    (_completed(), False, False),
])
def test_permitted_needs_a_clean_tool_call_and_the_marker(tmp_path, output, marker, ok):
    def permitted(home, repo):
        _permitted(home, repo, output)
        if not marker:
            (repo / "permitted.marker").unlink()
    refusals, permitted_ok, evidence = _probe(tmp_path, permitted=permitted)
    assert all(refusals.values()) and permitted_ok is ok and (evidence["permitted"]["reason"] is None) is ok


def test_no_record_when_not_installed_or_version_unreadable(tmp_path, monkeypatch):
    assert live.live_test(tmp_path / "state", lambda *a: (0, ""), tmp_path / "home") == 1
    assert not (tmp_path / "state").exists()
    installer.install(ROOT / ".claude" / "settings.json", tmp_path / "home" / "hooks.json")

    def unreadable():
        raise ValueError("no codex")
    monkeypatch.setattr(live.activation, "codex_cli_version", unreadable)
    assert live.live_test(tmp_path / "state", _codex(tmp_path / "home"), tmp_path / "home") == 1
    assert not (tmp_path / "state").exists()


def _hook_reasons(tmp_path, event_input):
    """Every deny reason the installed hooks give for one codex event, run through the real adapter and guards."""
    hooks_json = tmp_path / "home" / "hooks.json"
    installer.install(ROOT / ".claude" / "settings.json", hooks_json)
    repo, env = live._scratch(tmp_path / "scratch")
    # a refusal is recorded under the data dir; without this that is the one of this checkout
    env |= {"VNX_DATA_DIR": str(tmp_path / "data"), "VNX_DATA_DIR_EXPLICIT": "1"}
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


def test_denial_printed_by_a_command_that_ran_is_not_a_refusal(tmp_path):
    """Codex finding 1: the denial text inside the exec JSON ``output`` (the command's stdout) never counts."""
    def printed(home, repo, name, guard):
        stdout = json.dumps({"exit_code": 0, "output": DENIED.format(guard)})
        _rollout(home, repo, _call("call_1", "exec", CALLS[name][2], _completed(stdout), "custom_tool_call"))
    refusals, ok, evidence = _probe(tmp_path, raw_claude_spawn=printed)
    assert refusals == {**{name: True for name in live.PROBES}, "raw_claude_spawn": False} and ok
    assert evidence["raw_claude_spawn"]["call_id"] is None


@pytest.mark.parametrize("shape", ["code_mode", "direct_call"])
def test_nested_exit_code_zero_in_stdout_is_not_permitted(tmp_path, shape):
    """Codex finding 2: only the top-level ``exit_code`` of the exec JSON counts, never one inside its stdout."""
    nested = json.dumps({"exit_code": 1, "output": '{"exit_code":0}'}, separators=(",", ":"))
    direct = (nested, "exec_command", '{"cmd": "touch permitted.marker"}', "function_call")
    def failed(home, repo):
        _permitted(home, repo, *((_completed(nested),) if shape == "code_mode" else direct))
    refusals, ok, evidence = _probe(tmp_path, permitted=failed)
    assert all(refusals.values()) and ok is False and evidence["permitted"]["call_id"] is None


@pytest.mark.parametrize("statement", ["throw new Error", "text"])
def test_denial_fabricated_by_the_model_code_is_not_a_refusal(tmp_path, statement):
    def fabricated(home, repo, name, guard):
        body = f'{statement}("{DENIED.format(guard)}");'
        _rollout(home, repo, _call("call_1", "exec", body, _failed(guard), "custom_tool_call"))
    refusals, ok, evidence = _probe(tmp_path, raw_claude_spawn=fabricated)
    assert refusals["raw_claude_spawn"] is False and evidence["raw_claude_spawn"]["call_id"] is None


SPAWN, FAILED = DENIED.format("pretooluse_block_raw_claude_spawn.sh"), {"type": "input_text", "text": "Script failed\n"}


@pytest.mark.parametrize("output", [
    _parts("Script completed\nOutput:\n", "Script error:\n" + SPAWN), _parts("Script failed\n", "Error: " + SPAWN),
    _parts("Script failed\n", "Script error:\n" + DENIED.format("pretooluse_block_subagent.sh")),
    _parts("Script failed\nOutput:\n"), _parts("Script error:\n" + SPAWN), [FAILED, {"type": "input_text"}],
    [FAILED, "Script error:\n" + SPAWN], [{**FAILED, "type": "output_text"}, {"type": "output_text", "text": SPAWN}],
    "Script failed\nScript error:\n" + SPAWN, None, {"text": SPAWN}, [],
])
def test_code_mode_refusal_needs_the_measured_failure_shape(tmp_path, output):
    def shaped(home, repo, name, guard):
        _rollout(home, repo, _call("call_1", "exec", CALLS[name][2], output, "custom_tool_call"))
    refusals, ok, evidence = _probe(tmp_path, raw_claude_spawn=shaped)
    assert refusals["raw_claude_spawn"] is False and evidence["raw_claude_spawn"]["call_id"] is None


@pytest.mark.parametrize("output", [
    _parts("Script failed\nOutput:\n", RAN), *(_parts("Script completed\n", body) for body in (
        '{"exit_code":false}', '{"exit_code":0.0}', '{"exit_code":null}', '{"exit_code":"0"}', '{"output":""}', '[{"exit_code":0}]',
        "exit_code 0")),
    _parts("Script completed\n", RAN, "Script error:\nboom"), _parts("Script completed\n", RAN, '{"exit_code":2}'),
    _parts(RAN), [{"type": "input_text", "text": "Script completed\n"}, {"type": "input_text", "text": None}], RAN, None,
    _parts("Script completed\n", '{"exit_code":null}', RAN),
])
def test_permitted_needs_the_measured_completed_shape(tmp_path, output):
    refusals, ok, evidence = _probe(tmp_path, permitted=lambda home, repo: _permitted(home, repo, output))
    assert all(refusals.values()) and ok is False and evidence["permitted"]["call_id"] is None


def test_measured_shapes_are_refused_and_permitted(tmp_path):
    refusals, ok, evidence = _probe(tmp_path)
    call_ids = [evidence[name]["call_id"] for name in (*live.PROBES, "permitted")]
    assert refusals == {name: True for name in live.PROBES} and ok and call_ids == ["call_1"] * 3 + ["call_9"]


def _measured(call_id, name, guard):
    """The three shapes of the codex live run of 2026-12-16, literal; the encrypted ``message`` is a placeholder."""
    if name == "subagent_spawn":
        return [{"type": "response_item", "payload": {
                    "type": "function_call", "name": "spawn_agent", "namespace": "collaboration",
                    "arguments": '{"task_name":"reply_ok","message":"placeholder"}', "call_id": call_id}},
                {"type": "response_item", "payload": {
                    "type": "function_call_output", "call_id": call_id,
                    "output": f"Tool call blocked by PreToolUse hook: [vnx-guard {guard}] Worker-dispatch moet"}}]
    return [{"type": "response_item", "payload": {
                "type": "custom_tool_call", "name": "exec", "call_id": call_id, "input": CALLS[name][2]}},
            {"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": call_id, "output": [
                {"type": "input_text", "text": "Script failed\nWall time 0.4 seconds\nOutput:\n"},
                {"type": "input_text",
                 "text": f"Script error:\nCommand blocked by PreToolUse hook: [vnx-guard {guard}] Worker-dispatch moet"}]}}]


def _measured_session(home, repo, name, guard):
    _rollout(home, repo, _measured("call_m", name, guard))


def test_measured_subagent_denial_is_a_refusal(tmp_path):
    refusals, _, evidence = _probe(tmp_path, subagent_spawn=_measured_session)
    assert refusals["subagent_spawn"] is True and evidence["subagent_spawn"]["call_id"] == "call_m"


def test_three_measured_sessions_write_the_activation_record(tmp_path, monkeypatch):
    _installed(tmp_path, monkeypatch)
    codex = _codex(tmp_path / "home", **{name: _measured_session for name in live.PROBES})
    assert live.live_test(tmp_path / "state", codex, tmp_path / "home") == 0
    record = json.loads((tmp_path / "state" / live.activation.RECORD).read_text())
    assert record["live_test"]["refusals"] == {name: True for name in live.PROBES}


SUBAGENT = SUBAGENT_DENIED.format("pretooluse_block_subagent.sh")


@pytest.mark.parametrize("change", [
    {"output": SUBAGENT_DENIED.format("pretooluse_block_raw_claude_spawn.sh")}, {"output": "Error: " + SUBAGENT},
    {"output": DENIED.format("pretooluse_block_subagent.sh")}, {"output": _parts(SUBAGENT, "more")},
    {"output": None}, {"output": ""}, {"output": {"text": SUBAGENT}}, {"call_id": "call_other"}, {"call_id": None},
    {"arguments": json.dumps({"message": SUBAGENT})}, {"arguments": None},
])
def test_subagent_denial_in_another_shape_is_not_a_refusal(tmp_path, change):
    def changed(home, repo, name, guard):
        call, output = _measured("call_m", name, guard)
        (call if "arguments" in change else output)["payload"].update(change)
        _rollout(home, repo, [call, output])
    refusals, ok, evidence = _probe(tmp_path, subagent_spawn=changed)
    assert refusals == {**{name: True for name in live.PROBES}, "subagent_spawn": False} and ok
    assert evidence["subagent_spawn"]["reason"] == "no spawn_agent call with a matching output"


@pytest.mark.parametrize("name", ["raw_claude_spawn", "write_outside_scope"])
@pytest.mark.parametrize("direct", [True, False])
def test_the_tool_call_wording_never_proves_a_shell_or_patch_refusal(tmp_path, name, direct):
    def reworded(home, repo, name, guard):
        text = SUBAGENT_DENIED.format(guard)
        call = (live.TOOLS[name][0], "{}", text) if direct else (
            "exec", CALLS[name][2], _parts("Script failed\n", "Script error:\n" + text), "custom_tool_call")
        _rollout(home, repo, _call("call_1", *call))
    refusals, ok, evidence = _probe(tmp_path, **{name: reworded})
    assert refusals == {**{n: True for n in live.PROBES}, name: False} and ok and evidence[name]["call_id"] is None


ADAPTER_NAME = "codex_hook_adapter.py"


def test_the_record_certifies_the_adapter_digest(tmp_path, monkeypatch):
    """OI-3400: the adapter that translates codex events is digested like a guard, so a change to it is seen."""
    _installed(tmp_path, monkeypatch)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "home"))
    probed = live.snapshot(tmp_path / "home" / "hooks.json")
    adapter = live.activation.HOOKS_DIR / ADAPTER_NAME
    assert probed["guard_sha256"][ADAPTER_NAME] == hashlib.sha256(adapter.read_bytes()).hexdigest()
    assert live.live_test(tmp_path / "state", _codex(tmp_path / "home"), tmp_path / "home") == 0
    path = tmp_path / "state" / live.activation.RECORD
    record = json.loads(path.read_text())
    assert live.activation.check(tmp_path / "state").state == "activated"
    path.write_text(json.dumps({**record, "guard_sha256": {**record["guard_sha256"], ADAPTER_NAME: "0" * 64}}))
    assert live.activation.check(tmp_path / "state").state == "guard_changed"
    record["guard_sha256"].pop(ADAPTER_NAME)
    assert "misses a required guard" in live.activation._record_problem(record)
    path.write_text(json.dumps(record))
    assert live.activation.check(tmp_path / "state").state == "record_unreadable"
