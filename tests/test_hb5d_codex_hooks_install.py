"""HB-5d: the codex hooks.json registration keeps every hook that is not the adapter's own."""
import importlib
import json
import shlex
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SETTINGS = ROOT / ".claude" / "settings.json"
sys.path[:0] = [str(ROOT / "scripts" / "lib" / "adapters"), str(ROOT / "scripts" / "lib")]
installer = importlib.import_module("codex_hooks_install")
GUARDS = tuple(g for g in importlib.import_module("codex_t0_activation").GUARDS if g.endswith(".sh"))
A, G, HEX = f"/old/checkout/scripts/hooks/{installer.ADAPTER.name}", "/old/checkout/scripts/hooks/g.sh", "0" * 64
ADAPTER_CMD = f"python3 {A} --sha256 {HEX} --timeout 5 {G}"
UNRELATED = {"type": "command", "command": "my-own-security-hook", "timeout": 7}


def write(path, pre_tool_use, **other):
    path.write_text(json.dumps({"hooks": {"PreToolUse": pre_tool_use, **other}}, indent=2) + "\n")


def test_install_keeps_unrelated_entry_byte_for_byte_and_second_run_is_noop(tmp_path):
    hooks_json = tmp_path / "hooks.json"
    own = {"matcher": "Bash", "hooks": [UNRELATED], "x-note": "ünïcode"}
    write(hooks_json, [own], Stop=[own])
    assert installer.check(SETTINGS, hooks_json) is not None and installer.install(SETTINGS, hooks_json)
    doc = json.loads(hooks_json.read_text())
    assert json.dumps(doc["hooks"]["PreToolUse"][0]) == json.dumps(own) and doc["hooks"]["Stop"] == [own]
    assert "ünïcode" in hooks_json.read_text()
    commands = sorted(e["hooks"][0]["command"].rsplit("/", 1)[1] for e in doc["hooks"]["PreToolUse"][1:])
    assert commands == sorted(GUARDS)  # one adapter entry per Claude PreToolUse guard
    before = hooks_json.read_bytes()
    assert installer.install(SETTINGS, hooks_json) is False and hooks_json.read_bytes() == before
    assert installer.check(SETTINGS, hooks_json) is None


def test_mixed_entry_keeps_the_unrelated_command_and_its_fields(tmp_path):
    hooks_json = tmp_path / "hooks.json"
    mixed = {"matcher": "Bash", "hooks": [{"type": "command", "command": ADAPTER_CMD}, UNRELATED], "id": "m"}
    only_ours = {"hooks": [{"type": "command", "command": ADAPTER_CMD}]}
    write(hooks_json, [mixed, only_ours])
    assert "stale or mixed" in installer.check(SETTINGS, hooks_json)
    installer.install(SETTINGS, hooks_json)
    pre = json.loads(hooks_json.read_text())["hooks"]["PreToolUse"]
    assert pre[0] == {"matcher": "Bash", "hooks": [UNRELATED], "id": "m"}
    assert len(pre) == 1 + len(GUARDS) and all(ADAPTER_CMD not in json.dumps(e) for e in pre)
    assert installer.check(SETTINGS, hooks_json) is None


def test_check_fails_on_missing_guard_entry(tmp_path):
    hooks_json, settings = tmp_path / "hooks.json", tmp_path / "settings.json"
    installer.install(SETTINGS, hooks_json)
    claude = json.loads(SETTINGS.read_text())
    claude["hooks"]["PreToolUse"].append({"hooks": [{"command": "bash scripts/hooks/pretooluse_block_subagent.sh",
                                                     "timeout": 3}]})
    settings.write_text(json.dumps(claude))
    assert "1 missing" in installer.check(settings, hooks_json)
    pre = json.loads(hooks_json.read_text())["hooks"]["PreToolUse"]
    write(hooks_json, pre[1:])  # a Claude guard without its codex entry
    assert "1 missing" in installer.check(SETTINGS, hooks_json)


def test_check_fails_on_stale_adapter_command(tmp_path):
    hooks_json = tmp_path / "hooks.json"
    installer.install(SETTINGS, hooks_json)
    pre = json.loads(hooks_json.read_text())["hooks"]["PreToolUse"]
    write(hooks_json, pre + [{"hooks": [{"type": "command", "command": ADAPTER_CMD}]}])
    assert "1 stale or mixed" in installer.check(SETTINGS, hooks_json)
    write(hooks_json, pre + [pre[0]])  # a duplicate is also something else calling the adapter
    assert installer.check(SETTINGS, hooks_json) is not None
    assert installer.main(["check", "--codex-home", str(tmp_path)]) == 1


@pytest.mark.parametrize("body", ["[1]", "{not json", json.dumps({"hooks": {"PreToolUse": [
    {"hooks": {"command": ADAPTER_CMD}}]}}), json.dumps({"hooks": {"PreToolUse": [{"hooks": [ADAPTER_CMD]}]}})])
def test_install_refuses_corrupt_or_unfilterable_file_and_check_fails(tmp_path, body):
    hooks_json = tmp_path / "hooks.json"
    hooks_json.write_text(body)
    with pytest.raises(ValueError):
        installer.install(SETTINGS, hooks_json)
    assert hooks_json.read_text() == body and installer.check(SETTINGS, hooks_json) is not None


@pytest.mark.parametrize("command", ["python3 /opt/company/check_codex_hook_adapter.py",
                                     f"python3 /x/scripts/hooks/{installer.ADAPTER.name}.bak --sha256 {'0' * 64} g.sh",
                                     f"echo {installer.ADAPTER.name}", f"python3 /x/{installer.ADAPTER.name} --sha256 a",
                                     f"python3 /x/scripts/hooks/{installer.ADAPTER.name} g.sh", f"python3 /x/scripts/hooks/{installer.ADAPTER.name} --sha256 'unclosed",
                                     f"echo /opt/company/scripts/hooks/{installer.ADAPTER.name} --sha256 audit-marker",
                                     f"bash {A} --sha256 {HEX} --timeout 10 {G}", f"python3 {A} --sha256 {'A' * 64} --timeout 10 {G}",
                                     f"python3 {A} --sha256 {HEX[1:]} --timeout 10 {G}", f"{ADAPTER_CMD} extra",
                                     f"python3 {A} --sha256 {HEX} --timeout 10 /other/scripts/hooks/g.sh",
                                     f"python3 {A} --sha256 {HEX} --timeout ten {G}", f"python3 rel/scripts/hooks/{installer.ADAPTER.name} --sha256 {HEX} --timeout 10 rel/scripts/hooks/g.sh"])
def test_foreign_command_with_the_adapter_name_survives_byte_for_byte(tmp_path, command):
    hooks_json = tmp_path / "hooks.json"
    foreign = [{"hooks": [{"type": "command", "command": command}]}, {"hooks": {"command": command}}]
    write(hooks_json, foreign)
    installer.install(SETTINGS, hooks_json)
    pre = json.loads(hooks_json.read_text())["hooks"]["PreToolUse"]
    assert [json.dumps(e) for e in pre[:2]] == [json.dumps(e) for e in foreign] and len(pre) == 2 + len(GUARDS)
    assert installer.check(SETTINGS, hooks_json) is None


def test_previous_registration_from_another_checkout_is_replaced_not_duplicated(tmp_path):
    hooks_json = tmp_path / "hooks.json"
    write(hooks_json, [{"hooks": [{"type": "command", "command": ADAPTER_CMD, "timeout": 15}]}])
    installer.install(SETTINGS, hooks_json)
    pre = json.loads(hooks_json.read_text())["hooks"]["PreToolUse"]
    assert pre == installer.expected_entries(SETTINGS) and installer.check(SETTINGS, hooks_json) is None


def test_full_registration_written_from_another_root_with_other_digests_is_replaced(tmp_path):
    hooks_json, old = tmp_path / "hooks.json", installer.expected_entries(SETTINGS)
    for entry in old:
        tokens = shlex.split(entry["hooks"][0]["command"])
        tokens[1], tokens[3], tokens[6] = A, "f" * 64, f"{Path(A).parent}/{Path(tokens[6]).name}"
        entry["hooks"][0]["command"] = shlex.join(tokens)
    write(hooks_json, old)
    assert "stale or mixed" in installer.check(SETTINGS, hooks_json) and installer.install(SETTINGS, hooks_json)
    pre = json.loads(hooks_json.read_text())["hooks"]["PreToolUse"]
    assert pre == installer.expected_entries(SETTINGS) and installer.check(SETTINGS, hooks_json) is None
