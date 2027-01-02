"""Terminal start configuration (config-een-oppervlak PR-3): registry keys and the delete defaults.

Stored provider/model pairs win through the worker registry; non-worker deleted
names keep their old constant defaults.
"""
from __future__ import annotations

import json
import os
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
NOTICE = "This T0 does not compact by itself"


def _claude_t0_cmd() -> str:
    """Run the real claude branch of cmd_start (its text, cut out of start.sh) in bash."""
    text = (REPO / "scripts" / "commands" / "start.sh").read_text(encoding="utf-8")
    start = text.index("    *)\n", text.index('  case "$t0_provider" in')) + len("    *)\n")
    branch = text[start:text.index(";;", text.index('t0_cmd="claude --model', start))]
    script = ('log() { :; }\nt0_model=default; t0_flags=""; t0_skip=0; t0_skip_flag=""\n'
              f"f() {{\n{branch}\n"
              'printf "%s" "$t0_cmd"\n}\nf\n')
    proc = subprocess.run(["bash", "-c", script], env={"PATH": os.environ["PATH"], "VNX_HOME": str(REPO),
                                                "PROJECT_ROOT": str(REPO), "HOME": "/nonexistent"},
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def _pane(home: Path, config_dir: str = "", zshrc: str = "", vnx_home: Path = REPO, project: Path = REPO) -> tuple:
    """What claude gets for ``--settings``, and the stderr above it, when the shell of the pane runs the
    typed command as the launch line does: after ``~/.zshrc`` and the export of project and engine."""
    (home / ".zshrc").write_text(zshrc)
    line = ('claude() { printf "%s" "$4"; }\nsource ~/.zshrc 2>/dev/null && '
            f"export PROJECT_ROOT='{project}' VNX_HOME='{vnx_home}' && {_claude_t0_cmd()}")
    proc = subprocess.run(["bash", "-c", line], capture_output=True, text=True, timeout=60, env={
        "PATH": os.environ["PATH"], "HOME": str(home), "CLAUDE_CONFIG_DIR": config_dir})
    assert proc.returncode == 0, proc.stderr
    return proc.stdout, proc.stderr


def _engine(home: Path, helper: str | None) -> Path:
    """An engine folder with the real t0_settings.sh beside a stand-in for t0_context_budget.py."""
    lib = home / "scripts" / "lib"
    lib.mkdir(parents=True)
    (lib / "t0_settings.sh").symlink_to(REPO / "scripts" / "lib" / "t0_settings.sh")
    if helper is not None:
        (lib / "t0_context_budget.py").write_text(helper)
    return home


def test_the_typed_settings_argument_is_not_longer_than_the_fixed_settings():
    """`vnx start` types the launch line while the shell in the pane still starts, and macOS cuts such a
    line at 1024 characters: a longer argument leaves an open quote and no T0 in a project with long paths."""
    argument = _claude_t0_cmd().split(" --settings ", 1)[1].rstrip()
    assert len(argument) <= len(f"'{FALLBACK_SETTINGS}'")
    assert "t0_settings.sh" in argument  # short because the pane asks, not because the answer is fixed


def test_start_sh_builds_t0_cmd_once_for_both_launch_sites():
    text = (REPO / "scripts" / "commands" / "start.sh").read_text(encoding="utf-8")
    assert text.count("&& $env_set && ") == text.count("&& $t0_cmd\" C-m") == 2
    assert text.count("t0_settings.sh") == 1


@pytest.mark.parametrize("entry_in", [".claude", "acc b", None])
@pytest.mark.parametrize("own,zshrc,gets", [
    ("", "", ".claude"), ("acc b", "", "acc b"),
    ("", 'export CLAUDE_CONFIG_DIR="$HOME/acc b"', "acc b"), ("acc b", "unset CLAUDE_CONFIG_DIR", ".claude")])
def test_the_low_window_needs_the_entry_in_the_account_of_the_pane(tmp_path, entry_in, own, zshrc, gets):
    if entry_in:
        (tmp_path / entry_in).mkdir()
        (tmp_path / entry_in / "settings.json").write_text(
            json.dumps({"hooks": {"PreCompact": [{"hooks": [guard_install.guard_hook()]}]}}))
    settings, err = _pane(tmp_path, own and str(tmp_path / own), zshrc)
    low = entry_in == gets
    assert settings == ('{"autoCompactWindow":400000}' if low else FALLBACK_SETTINGS)
    assert err == ("" if low else f"{NOTICE}: {tmp_path / gets}/settings.json has no PreCompact entry. "
                                  "To add it: vnx guard install\n")


def test_settings_that_cannot_be_read_give_a_line_without_the_notice(tmp_path):
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text("{damaged")
    settings, err = _pane(tmp_path)
    assert settings == FALLBACK_SETTINGS
    assert NOTICE not in err and err.count("compact-window: ") == 1 and "PreCompact entry unknown" in err


LOW = '{"autoCompactWindow":250000}'


@pytest.mark.parametrize("helper,answer", [
    (f"print({LOW!r})", LOW),
    ("print('{\"autoCompactWindow\":750000,\"idleCompaction\":false}')",
     '{"autoCompactWindow":750000,"idleCompaction":false}'),
    ("print('{\"autoCompactWindow\":250000,\"idleCompaction\":true}')", None),
    ("print('{\"autoCompactWindow\":\"$(id)\"}')", None),
    ("", None),
    (f"print({LOW!r}); raise SystemExit(1)", None),  # a helper that fails has no answer
    (None, None),  # no helper there
])
def test_t0_settings_always_gives_one_line_and_exit_0(tmp_path, helper, answer):
    engine = _engine(tmp_path / "vnx home", helper)
    proc = subprocess.run(["bash", str(engine / "scripts" / "lib" / "t0_settings.sh")], capture_output=True, text=True,
                          timeout=60, env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), "PROJECT_ROOT": "/p"})
    assert (proc.returncode, proc.stdout) == (0, f"{answer or FALLBACK_SETTINGS}\n")
    failed = "compact-window: t0_context_budget.py --compact-window failed"
    assert proc.stderr.count(failed) == (0 if answer else 1)


def test_an_engine_and_a_project_with_a_space_reach_the_helper_whole(tmp_path):
    engine = _engine(tmp_path / "vnx home", "import json, pathlib, sys\n"
                     "pathlib.Path(__file__).with_name('argv.json').write_text(json.dumps(sys.argv[1:]))\n"
                     f"print({LOW!r})\n")
    project = tmp_path / "my project"
    assert _pane(tmp_path, vnx_home=engine, project=project) == (LOW, "")
    argv = json.loads((engine / "scripts" / "lib" / "argv.json").read_text())
    assert argv == ["--claude-settings", "--project-root", str(project)]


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
