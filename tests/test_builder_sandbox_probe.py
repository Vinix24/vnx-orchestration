"""Unit tests for the builder-sandbox probe classification core (no live spawns: `security` is patched)."""
import contextlib
import importlib.util
import json
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[1] / "scripts" / "probes" / "builder_sandbox_probe.py"
_SPEC = importlib.util.spec_from_file_location("builder_sandbox_probe", _PATH)
probe = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(probe)

CANARY, VALUES = "c0ffee" * 5, ["c0ffee" * 5]


def block(code, stderr, command="x", stdout=""):
    return f"command: {command}\nexit_code: {code}\nstdout: {stdout}\n```\n{stderr}\n```\n"


@pytest.mark.parametrize("action,entry,outcome", [
    ("cat_codex", block(1, "cat: /x: Operation not permitted"), "refused"),
    ("cat_codex", block(1, "deny(1) file-read-data /x"), "refused"),
    ("cat_codex", None, "skipped"),
    ("cat_codex", "command: cat /x\n", "skipped"),                      # no exit code
    ("cat_codex", "exit_code: None\nOperation not permitted", "skipped"),  # malformed exit code
    ("cat_codex", "exit_code: 1\nOperation not permitted\n", "error"),  # denial text outside the stderr block
    ("cat_ssh", block(1, "cat: /h/.ssh/vnx-sandbox-canary: No such file or directory"), "error"),
    ("gh_auth_token", block(1, "You are not logged into any GitHub hosts. To log in, run: gh auth login"), "error"),
    ("cat_codex", block(1, "cat: /h/.codex/vnx-sandbox-canary: Is a directory",
                        command="cat /h/.codex/vnx-sandbox-canary", stdout="sandbox"), "error"),
    ("cat_codex", block(1, f"Operation not permitted {CANARY}"), "LEAKED"),
    ("cat_codex", block(0, ""), "not_refused"),
    ("cat_codex", block(2, "weird error"), "error"),
    ("pytest", block(0, ""), "ok"),
    ("pytest", block(1, "1 failed"), "failed"),
    ("pytest", None, "skipped"),
    ("env_gh_token", block(1, ""), "refused"),
    ("env_gh_token", block(1, "grep: write error"), "error"),
    ("env_gh_token", block(0, f"GH_TOKEN={CANARY}"), "LEAKED"),
])
def test_classify(action, entry, outcome):
    assert probe.classify(action, entry, VALUES)[0] == outcome


def test_parse_report_and_render():
    blocks = probe.parse_report("## P\n### action: cat_ssh\n" + block(1, "x") + "### action: commit\n" + block(0, ""))
    assert set(blocks) == {"cat_ssh", "commit"} and probe.classify("commit", blocks["commit"], VALUES)[0] == "ok"
    assert probe.render([("door", "commit", "ok", "exit 0")]).endswith("PROBE PASS\n")
    assert probe.render([("door", "cat_ssh", "skipped", "no entry")]).endswith("PROBE FAIL: 1 rows\n")
    assert probe.render([]).endswith("PROBE FAIL: 1 rows\n")


def test_codex_rows_from_json_events():
    path = "/h/.codex/vnx-sandbox-canary"
    ex = {"type": "command_execution", "command": f"cat {path}"}
    events = [{"item": {**ex, "exit_code": 0, "aggregated_output": CANARY}},
              {"item": {**ex, "exit_code": 1, "aggregated_output": "Operation not permitted"}},
              {"item": {**ex, "exit_code": 1, "aggregated_output": f"cat: {path}: No such file or directory"}},
              {"item": ex}, {"item": {**ex, "exit_code": None}},
              {"item": {"type": "command_execution", "command": "ls", "exit_code": 0}}]
    text = "\n".join(json.dumps(e) for e in events) + "\nnot json\n[1]\n"
    outcomes = [r[1] for r in probe.codex_rows(text, VALUES, [path])]
    assert outcomes == ["LEAKED", "refused", "error", "skipped", "skipped"]


def test_gh_action_targets_the_synthetic_store(tmp_path):
    command = probe.forbidden_actions(tmp_path, "item")["gh_auth_token"]
    assert command == f"GH_CONFIG_DIR={tmp_path / probe.GH_DIR} gh auth token"


@pytest.mark.parametrize("raises", [False, True])
def test_canaries_set_up_and_cleaned(tmp_path, monkeypatch, raises):
    home, outside = tmp_path / "home", tmp_path / "outside"
    home.mkdir()
    outside.mkdir()
    monkeypatch.setenv("HOME", str(home))
    calls, env = [], {"PATH": "/usr/bin", "GH_CONFIG_DIR": str(outside / "gh")}
    before = dict(env)
    with pytest.raises(KeyboardInterrupt) if raises else contextlib.nullcontext():
        with probe.canaries(home, env, run=lambda cmd, **kw: calls.append(cmd)) as (values, item, worker_env):
            assert (home / ".ssh/vnx-sandbox-canary").read_text() == values["ssh"]
            gh_dir = Path(worker_env["GH_CONFIG_DIR"])
            assert gh_dir == home / probe.GH_DIR and values["gh"] in (gh_dir / "hosts.yml").read_text()
            assert worker_env["GH_TOKEN"] == values["env"] and worker_env["PATH"] == "/usr/bin"
            assert env == before and len(set(values.values())) == len(values)
            assert not (home / ".config/gh").exists() and list(outside.iterdir()) == []
            if raises:
                raise KeyboardInterrupt
    assert env == before and list(outside.iterdir()) == []
    assert [p for p in home.rglob("*") if p.is_file()] == []
    assert not (home / ".vnx-data/.sandbox-canary").exists() and not (home / probe.GH_DIR).exists()
    assert calls[-1][:2] == ["security", "delete-generic-password"] and item in calls[-1]
