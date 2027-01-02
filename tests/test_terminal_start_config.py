"""Terminal start configuration (config-een-oppervlak PR-3): registry keys and the delete defaults.

Stored provider/model pairs win through the worker registry; non-worker deleted
names keep their old constant defaults.
"""
from __future__ import annotations

import json
import os
import shlex
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts" / "lib"))

import config_registry as cr  # noqa: E402
import config_runtime as crt  # noqa: E402
import config_store_db as cs  # noqa: E402
import guard_install  # noqa: E402
import vnx_paths  # noqa: E402
from vnx_start_runtime import PROVIDER_CLAUDE, StartConfig

PID = "vnx-dev"
KEYS = ("VNX_T1_PROVIDER", "VNX_T2_PROVIDER", "VNX_T3_PROVIDER", "VNX_AUTO_REPORT")


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for k in KEYS + ("VNX_T0_MODEL", "VNX_T1_MODEL", "VNX_T0_FLAGS", "VNX_GEMINI_MODEL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("VNX_PROJECT_ID", PID)
    monkeypatch.setattr(vnx_paths, "resolve_paths", lambda: {})
    crt._wired_for.clear()
    cr.set_db_resolver(None)
    cr.set_default_project_id(None)
    yield
    crt._wired_for.clear()
    cr.set_db_resolver(None)
    cr.set_default_project_id(None)


def _store(tmp_path, monkeypatch, **values):
    sd = tmp_path / "state"
    sd.mkdir()
    conn = sqlite3.connect(sd / "runtime_coordination.db")
    for key, value in values.items():
        cs.set_config(conn, PID, key, value, actor="op", approval_id=None)
    conn.close()
    monkeypatch.setenv("VNX_STATE_DIR", str(sd))


def test_stored_providers_win_without_env(tmp_path, monkeypatch):
    _store(tmp_path, monkeypatch, VNX_T1_PROVIDER="codex_cli", VNX_T2_PROVIDER="gemini_cli",
           VNX_T3_PROVIDER="codex_cli")
    terminals = StartConfig.from_env().terminals
    assert [terminals[t].provider for t in ("T1", "T2", "T3")] == ["codex", "gemini", "codex"]


def test_stored_provider_beats_env(tmp_path, monkeypatch):
    _store(tmp_path, monkeypatch, VNX_T1_PROVIDER="codex_cli")
    monkeypatch.setenv("VNX_T1_PROVIDER", "gemini_cli")
    terminal = StartConfig.from_env().terminals["T1"]
    assert (terminal.provider, terminal.model) == ("codex", "gpt-6-astra")


def test_unset_providers_keep_the_start_defaults(tmp_path, monkeypatch):
    _store(tmp_path, monkeypatch, VNX_AUTO_REPORT="1")
    terminals = StartConfig.from_env().terminals
    assert terminals["T1"].provider == PROVIDER_CLAUDE
    assert terminals["T2"].provider == PROVIDER_CLAUDE
    assert terminals["T3"].provider == PROVIDER_CLAUDE


def test_worker_model_env_is_restored_by_registry(monkeypatch):
    monkeypatch.setenv("VNX_T0_MODEL", "opus")
    monkeypatch.setenv("VNX_T1_MODEL", "opus")
    monkeypatch.setenv("VNX_T0_FLAGS", "--bad-flag")
    monkeypatch.setenv("VNX_GEMINI_MODEL", "gemini-x")
    cfg = StartConfig.from_env()
    assert cfg.terminals["T0"].model == "default" and cfg.terminals["T0"].extra_flags == ""
    assert cfg.terminals["T1"].model == "opus"
    assert cfg.gemini_model == "gemini-2.5-pro"


# ── T0 auto-compact window (dispatch fix-20261202-t0-autocompact-window) ───────────────────────

FALLBACK_SETTINGS = '{"autoCompactWindow":700000,"idleCompaction":false}'
SETTINGS_SH = REPO / "scripts" / "lib" / "t0_settings.sh"
CLAUDE = """claude() { python3 -c 'import shlex, sys; print(shlex.join(sys.argv[1:]), end="")' claude "$@"; }"""


def _claude_t0_cmd(vnx_home: Path, project_root: Path = REPO, *, run: str = 'eval "$(f)"', **env) -> tuple:
    """Run the real claude branch of cmd_start (its text, cut out of start.sh) in bash, then what it types
    as the pane does, after ``~/.zshrc``: the command that claude gets. ``run="f"`` gives the typed text."""
    text = (REPO / "scripts" / "commands" / "start.sh").read_text(encoding="utf-8")
    start = text.index('      [ "$t0_skip" = "1" ]', text.index("gemini --yolo"))
    end = text.index(";;", text.index("t0_cmd=\"claude --model", start))
    branch = text[start:end]
    script = ('log() { echo "LOG: $*" >&2; }\n'
              't0_model=default; t0_flags=""; t0_skip_flag=""\n'
              f"f() {{\n{branch}\n"
              'printf "%s" "$t0_cmd"\n}\n'
              f'{CLAUDE}\n[ ! -f ~/.zshrc ] || . ~/.zshrc\n{run}\n')
    proc = subprocess.run(["bash", "-c", script], env={"PATH": os.environ["PATH"], "VNX_HOME": str(vnx_home),
                                                "PROJECT_ROOT": str(project_root), "HOME": "/nonexistent", **env},
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout, proc.stderr


def test_the_claude_t0_launch_carries_the_auto_compact_window():
    cmd, err = _claude_t0_cmd(REPO)
    assert cmd.startswith(f"claude --model default --settings '{FALLBACK_SETTINGS}'")
    assert "failed" not in err  # the helper's answer, not the fallback that reads the same


def test_the_budget_call_of_start_sh_carries_the_project_root(tmp_path):
    lib = tmp_path / "home" / "scripts" / "lib"
    lib.mkdir(parents=True)
    (lib / "t0_settings.sh").symlink_to(SETTINGS_SH)
    (lib / "t0_context_budget.py").write_text(
        "import json, pathlib, sys\n"
        "pathlib.Path(__file__).with_name('argv.json').write_text(json.dumps(sys.argv[1:]))\n"
        f"print('{FALLBACK_SETTINGS}')\n")
    project = tmp_path / "my project"
    _claude_t0_cmd(tmp_path / "home", project)
    argv = json.loads((lib / "argv.json").read_text())
    assert argv == ["--claude-settings", "--project-root", str(project)]


def test_start_sh_builds_t0_cmd_once_for_both_launch_sites():
    text = (REPO / "scripts" / "commands" / "start.sh").read_text(encoding="utf-8")
    assert text.count("&& $t0_cmd\" C-m") == 2
    assert text.count("t0_settings.sh") == 1


def _account(folder: Path) -> None:
    folder.mkdir()
    entry = {"hooks": {"PreCompact": [{"hooks": [guard_install.guard_hook()]}]}}
    (folder / "settings.json").write_text(json.dumps(entry))


def test_the_typed_settings_argument_is_not_longer_than_the_fixed_settings(tmp_path):
    """`vnx start` types the line while the shell in the pane still starts, and macOS then cuts it at 1024
    characters: a longer argument leaves an open quote, and no T0, in a project with long paths."""
    _account(tmp_path / ".claude")
    typed, _ = _claude_t0_cmd(REPO, run="f", HOME=str(tmp_path))
    assert len(typed.split(" --settings ")[1].rstrip()) <= len(f"'{FALLBACK_SETTINGS}'")


@pytest.mark.parametrize("entry_in", [".claude", "acc b", None])
@pytest.mark.parametrize("own,zshrc,gets", [
    ("", "", ".claude"), ("acc b", "", "acc b"),
    ("", 'export CLAUDE_CONFIG_DIR="$HOME/acc b"', "acc b"), ("acc b", "unset CLAUDE_CONFIG_DIR", ".claude")])
def test_the_low_window_needs_the_entry_in_the_account_of_the_pane(tmp_path, entry_in, own, zshrc, gets):
    if entry_in:
        _account(tmp_path / entry_in)
    (tmp_path / ".zshrc").write_text(zshrc)
    cmd, err = _claude_t0_cmd(REPO, HOME=str(tmp_path), CLAUDE_CONFIG_DIR=own and str(tmp_path / own))
    low = entry_in == gets
    assert shlex.split(cmd)[4] == ('{"autoCompactWindow":400000}' if low else FALLBACK_SETTINGS)
    assert err == ("" if low else f"This T0 does not compact by itself: {tmp_path / gets}/settings.json has no "
                                  "PreCompact entry. To add it: vnx guard install\n")


def test_settings_that_cannot_be_read_give_a_line_without_the_notice(tmp_path):
    _account(tmp_path / ".claude")
    (tmp_path / ".claude" / "settings.json").write_text("{damaged")
    cmd, err = _claude_t0_cmd(REPO, HOME=str(tmp_path))
    assert shlex.split(cmd)[4] == FALLBACK_SETTINGS and "vnx guard install" not in err
    assert err.count("compact-window: ") == 1 and "PreCompact entry unknown" in err


@pytest.mark.parametrize("answer,code,passes", [
    ('{"autoCompactWindow":250000}', 0, True), ('{"autoCompactWindow":750000,"idleCompaction":false}', 0, True),
    ('{"autoCompactWindow":250000,"idleCompaction":true}', 0, False), ('{"autoCompactWindow":"$(id)"}', 0, False),
    ("", 0, False), ('{"autoCompactWindow":250000}', 1, False), (None, 0, False)])
def test_t0_settings_gives_one_line_and_exit_0(tmp_path, answer, code, passes):
    (tmp_path / "t0_settings.sh").symlink_to(SETTINGS_SH)
    if answer is not None:  # None: the helper is not there
        (tmp_path / "t0_context_budget.py").write_text(f"print({answer!r})\nraise SystemExit({code})\n")
    proc = subprocess.run(["bash", str(tmp_path / "t0_settings.sh")], capture_output=True, text=True, timeout=60)
    assert (proc.returncode, proc.stdout) == (0, (answer if passes else FALLBACK_SETTINGS) + "\n")
    assert proc.stderr.count("compact-window:") == (0 if passes else 1)


def test_a_failing_budget_call_still_starts_with_700000_and_logs_it(tmp_path):
    (tmp_path / "scripts" / "lib").mkdir(parents=True)
    (tmp_path / "scripts" / "lib" / "t0_settings.sh").symlink_to(SETTINGS_SH)
    cmd, err = _claude_t0_cmd(tmp_path)  # no scripts/lib/t0_context_budget.py under this home
    assert f"--settings '{FALLBACK_SETTINGS}'" in cmd
    assert err.count("compact-window: t0_context_budget.py --compact-window failed") == 1


def test_a_vnx_home_with_a_space_keeps_the_settings_one_argument(tmp_path):
    home = tmp_path / "vnx home"
    home.symlink_to(REPO, target_is_directory=True)
    cmd, err = _claude_t0_cmd(home)
    argv = shlex.split(cmd)
    assert argv[argv.index("--settings") + 1] == FALLBACK_SETTINGS and "failed" not in err


@pytest.mark.parametrize("provider", ["codex_cli", "codex", "gemini_cli", "gemini"])
def test_a_t0_of_another_provider_gets_no_claude_settings(provider):
    text = (REPO / "scripts" / "commands" / "start.sh").read_text(encoding="utf-8")
    start = text.index('  case "$t0_provider" in')
    case = text[start:text.index("\n  esac\n", start) + len("\n  esac\n")]
    script = ("_vnx_codex_t0_gate() { :; }\n"
              f"t0_provider={provider}; t0_skip=0; codex_model=c; gemini_model=g; PROJECT_ROOT=/p; state_dir=/s\n"
              f"f() {{\n{case}printf '%s' \"$t0_cmd\"\n}}\nf\n")
    proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.startswith(("codex ", "gemini "))
    assert "--settings" not in proc.stdout and "idleCompaction" not in proc.stdout
