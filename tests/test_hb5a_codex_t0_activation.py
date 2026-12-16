"""A codex T0 starts only on a current guard proof (harness-bewijs HB-5a)."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
MODULE = REPO / "scripts" / "lib" / "adapters" / "codex_t0_activation.py"
START_SH = REPO / "scripts" / "commands" / "start.sh"
_spec = importlib.util.spec_from_file_location("codex_t0_activation", MODULE)
act = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(act)
_digest = lambda path: hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def env(tmp_path, monkeypatch):
    hooks, codex, state = tmp_path / "hooks", tmp_path / "codex", tmp_path / "state"
    hooks.mkdir(), codex.mkdir(), state.mkdir()
    for name in act.GUARDS:
        (hooks / name).write_text(f"#!/bin/sh\n# {name}\n")
    (codex / "hooks.json").write_text('{"hooks": {}}\n')
    monkeypatch.setenv("CODEX_HOME", str(codex))
    monkeypatch.setattr(act, "codex_cli_version", lambda: "0.177.0")
    record = {"schema_version": 1, "codex_cli_version": "0.177.0",
              "hooks_json_sha256": _digest(codex / "hooks.json"),
              "guard_sha256": {n: _digest(hooks / n) for n in act.GUARDS},
              "live_test": {"refusals": {n: True for n in act.REFUSALS}, "permitted_command_ok": True,
                            "ran_at": "2026-12-15T10:00:00Z", "ran_by": "T0"}}
    return {"hooks": hooks, "codex": codex, "state": state, "record": record, "mp": monkeypatch}


def _check(env, record=None):
    if record is not None:
        (env["state"] / act.RECORD).write_text(json.dumps(record))
    return act.check(env["state"], env["hooks"]).state


def test_complete_matching_record_activates_and_no_record_refuses(env):
    assert _check(env) == "no_record"
    assert _check(env, env["record"]) == "activated" and act.EXIT["activated"] == 0
    codes = [code for state, code in act.EXIT.items() if state != "activated"]
    assert all(codes) and len(set(codes)) == len(codes) == 7


@pytest.mark.parametrize("raw", ["", "{", "[]", "null", '{"schema_version": 2}'])
def test_unparsable_or_wrong_schema_is_unreadable(env, raw):
    (env["state"] / act.RECORD).write_text(raw)
    assert _check(env) == "record_unreadable"


@pytest.mark.parametrize("mutate", [
    lambda r: r.pop("codex_cli_version"),
    lambda r: r.update(hooks_json_sha256="abc"),
    lambda r: r["guard_sha256"].pop(act.GUARDS[0]),
    lambda r: r["guard_sha256"].update({"../evil.sh": "0" * 64}),
    lambda r: r["guard_sha256"].update({"/etc/passwd": "0" * 64}),
    lambda r: r["live_test"].pop("ran_by"),
    lambda r: r["live_test"].update(ran_at=None),
    lambda r: r["live_test"].pop("refusals"),
])
def test_malformed_field_is_unreadable(env, mutate):
    mutate(env["record"])
    assert _check(env, env["record"]) == "record_unreadable"


@pytest.mark.parametrize("value", [False, None, "yes", 1, "missing"])
@pytest.mark.parametrize("field", [*act.REFUSALS, "permitted_command_ok"])
def test_live_test_passes_only_on_true(env, field, value):
    live = env["record"]["live_test"]
    target = live if field == "permitted_command_ok" else live["refusals"]
    target.pop(field) if value == "missing" else target.update({field: value})
    assert _check(env, env["record"]) == "live_test_failed"


@pytest.mark.parametrize("change, state", [
    (lambda e: e["mp"].setattr(act, "codex_cli_version", lambda: "0.178.0"), "cli_version_changed"),
    (lambda e: e["mp"].setattr(act, "codex_cli_version", lambda: int("x")), "cli_version_unreadable"),
    (lambda e: (e["codex"] / "hooks.json").write_text("{}\n"), "hooks_changed"),
    (lambda e: (e["codex"] / "hooks.json").unlink(), "hooks_changed"),
    (lambda e: (e["hooks"] / act.GUARDS[1]).write_text("#!/bin/sh\nexit 0\n"), "guard_changed"),
    (lambda e: (e["hooks"] / act.GUARDS[2]).unlink(), "guard_changed"),
])
def test_a_change_invalidates_a_passing_record(env, change, state):
    assert _check(env, env["record"]) == "activated"
    change(env)
    assert _check(env) == state


def test_codex_version_parse_failure_raises(monkeypatch):
    done = subprocess.CompletedProcess(["codex"], 0, stdout="no version here\n", stderr="")
    monkeypatch.setattr(act.subprocess, "run", lambda *a, **k: done)
    pytest.raises(ValueError, act.codex_cli_version)


def test_cli_exit_codes(env):
    run_env = {**os.environ, "CODEX_HOME": str(env["codex"])}
    for raw, state in ((None, "no_record"), ("{", "record_unreadable")):
        if raw is not None:
            (env["state"] / act.RECORD).write_text(raw)
        done = subprocess.run(["python3", str(MODULE), "check", "--state-dir", str(env["state"])],
                              capture_output=True, text=True, env=run_env)
        assert done.returncode == act.EXIT[state] and done.stderr.startswith(f"{state}:")


def _run_start(tmp_path, provider):
    bin_dir, root, log, live = tmp_path / "bin", tmp_path / "project", tmp_path / "tmux.log", tmp_path / "live"
    bin_dir.mkdir(), root.mkdir(), live.touch()
    for name in ("tmux", "codex"):
        (bin_dir / name).write_text(f'#!/bin/sh\necho "{name} $*" >> "{log}"\ncase "$1" in has-session) '
                                    f'[ -f "{live}" ]; exit $?;; kill-session) rm "{live}";; esac\nexit 1\n')
        (bin_dir / name).chmod(0o755)
    script = (f'set -e\nlog() {{ echo "LOG $*"; }}\nerr() {{ echo "ERR $*" >&2; }}\n'
              f'vnx_kill_all_orchestration() {{ :; }}\nsource "{START_SH}"\ncmd_start\n')
    run_env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "VNX_HOME": str(REPO),
               "PROJECT_ROOT": str(root), "VNX_DATA_DIR": str(root / ".vnx-data"),
               "VNX_STATE_DIR": str(root / ".vnx-data" / "state"),
               "VNX_INTELLIGENCE_DIR": str(tmp_path / "intel"), "CODEX_HOME": str(tmp_path / "codex"),
               "VNX_T0_PROVIDER": provider, "VNX_T0_SKIP_PERMISSIONS": "1"}
    done = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=run_env,
                          stdin=subprocess.DEVNULL, timeout=120)
    return done, log.read_text() if log.exists() else ""


@pytest.mark.parametrize("provider", ["codex", "codex_cli"])
def test_start_refuses_codex_without_record(tmp_path, provider):
    done, calls = _run_start(tmp_path, provider)
    assert (tmp_path / "live").exists() and calls == "", calls  # no tmux or codex call: nothing was killed
    assert done.returncode != 0 and "codex T0 refused: no current guard proof (no_record" in done.stderr
    assert "stays refused until harness-bewijs HB-5b (dlv-b18e1f859a8d) writes" in done.stderr


def test_start_claude_path_reaches_the_session_start(tmp_path):
    done, calls = _run_start(tmp_path, "claude_code")
    assert "refused" not in done.stderr and "kill-session" in calls and "tmux new-session" in calls, done.stderr
