"""The T0 rotation guard reads its thresholds from the session project's project_config (TL-1)."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts" / "lib"))

import config_store_db  # noqa: E402
import guard_install  # noqa: E402
import t0_context_budget as budget  # noqa: E402

GUARD = REPO / "scripts" / "hooks" / "t0_context_guard.py"
BUDGET = REPO / "scripts" / "lib" / "t0_context_budget.py"
WARN, HARD = budget.WARN_KEY, budget.HARD_KEY


@pytest.fixture(autouse=True)
def _ambient_data_root_cleared(monkeypatch):
    """The in-process tests resolve the data root from the project, not from the runner's env."""
    for name in list(os.environ):
        if name.startswith("VNX_"):
            monkeypatch.delenv(name)


def _project(tmp_path: Path, name: str, values: dict) -> Path:
    root = tmp_path / name
    (root / ".git").mkdir(parents=True)
    (root / ".claude" / "terminals" / "T0").mkdir(parents=True)
    (root / ".claude" / "terminals" / "T0" / "CLAUDE.md").write_text("T0\n")
    (root / ".vnx-project-id").write_text(f"{name}\n")
    state = root / ".vnx-data" / "state"
    state.mkdir(parents=True)
    conn = sqlite3.connect(state / "runtime_coordination.db")
    try:
        for key, value in values.items():
            config_store_db.set_config(conn, name, key, value, actor="test", approval_id="appr-test")
    finally:
        conn.close()
    return root


def _transcript(tmp_path: Path, tokens: int) -> Path:
    path = tmp_path / "t.jsonl"
    entry = {"type": "assistant", "message": {"model": "claude-opus-5-6", "usage": {"input_tokens": tokens}}}
    path.write_text(json.dumps(entry) + "\n")
    return path


def _env(extra: dict) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("VNX_", "CLAUDE_"))}
    env["HOME"] = "/nonexistent"  # the window depends on the account's Claude settings
    env.update(extra)
    return env


def _guard(root: Path, transcript: Path, env: dict = None):
    payload = {"hook_event_name": "UserPromptSubmit", "cwd": str(root), "prompt": "hi",
               "session_id": "s1", "transcript_path": str(transcript)}
    return subprocess.run([sys.executable, str(GUARD)], input=json.dumps(payload), text=True,
                          capture_output=True, env=_env(env or {}), cwd=str(root))


def _warned(proc) -> bool:
    return "additionalContext" in proc.stdout


def _compact_window(root: Path):
    return subprocess.run([sys.executable, str(BUDGET), "--compact-window"], text=True,
                          capture_output=True, env=_env({}), cwd=str(root))


def test_project_config_row_moves_the_warn_band(tmp_path):
    root = _project(tmp_path, "proj-a", {WARN: "250000"})
    proc = _guard(root, _transcript(tmp_path, 260_000))
    assert proc.returncode == 0
    assert _warned(proc), proc.stderr


def test_without_a_row_260k_is_below_the_default_warn(tmp_path):
    root = _project(tmp_path, "proj-a", {})
    proc = _guard(root, _transcript(tmp_path, 260_000))
    assert proc.returncode == 0 and not _warned(proc)


def test_two_projects_each_get_their_own_value(tmp_path):
    a = _project(tmp_path, "proj-a", {WARN: "250000"})
    b = _project(tmp_path, "proj-b", {WARN: "300000"})
    tr = _transcript(tmp_path, 260_000)
    assert _warned(_guard(a, tr))
    assert not _warned(_guard(b, tr))
    assert budget.thresholds(a).warn == 250_000
    assert budget.thresholds(b).warn == 300_000


def test_no_store_gives_defaults_and_exit_zero(tmp_path):
    root = _project(tmp_path, "proj-a", {})
    (root / ".vnx-data" / "state" / "runtime_coordination.db").unlink()
    proc = _guard(root, _transcript(tmp_path, 450_000))
    assert proc.returncode == 0 and _warned(proc)
    assert budget.thresholds(root) == budget.Thresholds(400_000, 500_000, 600_000)


def test_locked_store_gives_env_value_one_stderr_line_exit_zero(tmp_path, capfd, monkeypatch):
    root = _project(tmp_path, "proj-a", {WARN: "250000"})
    db = root / ".vnx-data" / "state" / "runtime_coordination.db"
    locker = sqlite3.connect(db, isolation_level=None)
    locker.execute("PRAGMA journal_mode=DELETE")
    locker.execute("BEGIN EXCLUSIVE")
    try:
        monkeypatch.setenv(WARN, "123456")
        value = budget.thresholds(root).warn
        err = capfd.readouterr().err
        assert value == 123_456
        assert err.count("unreadable") == 1 and err.count("\n") == 1
        proc = _guard(root, _transcript(tmp_path, 260_000))
        assert proc.returncode == 0 and not _warned(proc)
        assert "unreadable" in proc.stderr
    finally:
        locker.execute("ROLLBACK")
        locker.close()


def test_locked_store_guard_process_prints_exactly_one_stderr_line_with_the_cause(tmp_path):
    root = _project(tmp_path, "proj-a", {WARN: "250000"})
    db = root / ".vnx-data" / "state" / "runtime_coordination.db"
    locker = sqlite3.connect(db, isolation_level=None)
    locker.execute("PRAGMA journal_mode=DELETE")
    locker.execute("BEGIN EXCLUSIVE")
    try:
        proc = _guard(root, _transcript(tmp_path, 260_000))
    finally:
        locker.execute("ROLLBACK")
        locker.close()
    lines = proc.stderr.splitlines()
    assert proc.returncode == 0
    assert len(lines) == 1, proc.stderr
    assert "database is locked" in lines[0] and "OperationalError" in lines[0]


def test_registry_logger_is_left_clean_after_thresholds(tmp_path):
    import logging
    root = _project(tmp_path, "proj-a", {})
    logger = logging.getLogger("config_registry")
    before = (list(logger.filters), logger.level, logger.propagate)
    budget.thresholds(root)
    assert (list(logger.filters), logger.level, logger.propagate) == before


def test_corrupt_store_gives_default_and_exit_zero(tmp_path):
    root = _project(tmp_path, "proj-a", {})
    (root / ".vnx-data" / "state" / "runtime_coordination.db").write_bytes(b"not a database" * 50)
    proc = _guard(root, _transcript(tmp_path, 450_000))
    assert proc.returncode == 0 and _warned(proc)
    assert "unreadable" in proc.stderr


@pytest.mark.parametrize("bad", ["abc", "0", "-5", " "])
def test_broken_value_gives_the_default(tmp_path, bad, monkeypatch):
    root = _project(tmp_path, "proj-a", {})
    monkeypatch.setenv(WARN, bad)
    assert budget.thresholds(root).warn == 400_000


def test_override_env_wins_over_the_project_row(tmp_path):
    root = _project(tmp_path, "proj-a", {WARN: "250000"})
    proc = _guard(root, _transcript(tmp_path, 260_000), {"VNX_OVERRIDE_T0_ROTATE_WARN_TOKENS": "300000"})
    assert proc.returncode == 0 and not _warned(proc)


def test_wrong_order_gives_defaults_for_all_three(tmp_path, capfd):
    root = _project(tmp_path, "proj-a", {WARN: "700000"})
    assert budget.thresholds(root) == budget.Thresholds(400_000, 500_000, 600_000)
    assert "break warn < force < hard" in capfd.readouterr().err


def test_compact_window_follows_the_project_row(tmp_path):
    root = _project(tmp_path, "proj-a", {HARD: "650000"})
    proc = _compact_window(root)
    assert proc.returncode == 0
    assert proc.stdout.strip() == str(650_000 + budget.COMPACT_MARGIN_TOKENS)


def test_compact_window_wrong_order_uses_defaults(tmp_path):
    root = _project(tmp_path, "proj-a", {HARD: "450000"})
    proc = _compact_window(root)
    assert proc.stdout.strip() == "700000"
    assert "break warn < force < hard" in proc.stderr


def _central_project(tmp_path: Path, name: str, values: dict):
    """A project root without a local store, and a central data home holding its 250000 row."""
    home = tmp_path / "data-home"
    state = home / name / "state"
    state.mkdir(parents=True)
    conn = sqlite3.connect(state / "runtime_coordination.db")
    try:
        for key, value in values.items():
            config_store_db.set_config(conn, name, key, value, actor="test", approval_id="appr-test")
    finally:
        conn.close()
    root = tmp_path / "proj"
    (root / ".git").mkdir(parents=True)
    (root / ".claude" / "terminals" / "T0").mkdir(parents=True)
    (root / ".claude" / "terminals" / "T0" / "CLAUDE.md").write_text("T0\n")
    (root / ".vnx-project-id").write_text(f"{name}\n")
    return root, home


def test_central_store_row_moves_the_warn_band(tmp_path):
    root, home = _central_project(tmp_path, "proj-a", {WARN: "250000"})
    assert not (root / ".vnx-data").exists()
    unrelated = tmp_path / "elsewhere"
    unrelated.mkdir()
    env = {"VNX_DATA_HOME": str(home), "VNX_STATE_DIR": str(unrelated)}
    proc = _guard(root, _transcript(tmp_path, 260_000), env)
    assert proc.returncode == 0
    assert _warned(proc), proc.stderr


def test_central_store_without_a_row_stays_below_the_default(tmp_path):
    root, home = _central_project(tmp_path, "proj-a", {})
    proc = _guard(root, _transcript(tmp_path, 260_000), {"VNX_DATA_HOME": str(home)})
    assert proc.returncode == 0 and not _warned(proc)


def test_central_store_via_home_directory(tmp_path):
    root, home = _central_project(tmp_path, "proj-a", {WARN: "250000"})
    fake_home = tmp_path / "home"
    (fake_home / ".vnx-data").mkdir(parents=True)
    (fake_home / ".vnx-data" / "proj-a").symlink_to(home / "proj-a")
    proc = _guard(root, _transcript(tmp_path, 260_000), {"HOME": str(fake_home)})
    assert _warned(proc), proc.stderr


def test_unresolvable_project_id_gives_defaults_one_stderr_line(tmp_path, capfd):
    root, _ = _central_project(tmp_path, "proj-a", {})
    (root / ".vnx-project-id").write_text("Not A Valid Id\n")
    assert budget.thresholds(root) == budget.Thresholds(400_000, 500_000, 600_000)
    err = capfd.readouterr().err
    assert "unreadable" in err and err.count("\n") == 1


def _cli(cwd: Path, *args: str):
    return subprocess.run([sys.executable, str(BUDGET), *args], text=True, capture_output=True,
                          env=_env({"CLAUDE_PROJECT_DIR": str(cwd)}), cwd=str(cwd))


@pytest.mark.parametrize("option,of_a,of_b,of_none", [
    ("--compact-window", "750000", "850000", "700000"),
    ("--claude-settings", '{"autoCompactWindow":750000,"idleCompaction":false}',
     '{"autoCompactWindow":850000,"idleCompaction":false}',
     '{"autoCompactWindow":700000,"idleCompaction":false}'),
    ("--effort", "low", "high", "xhigh"),
])
def test_project_root_option_names_the_only_project(tmp_path, option, of_a, of_b, of_none):
    a = _project(tmp_path, "proj-a", {HARD: "650000", budget.EFFORT_KEY: "low"})
    b = _project(tmp_path, "proj-b", {HARD: "750000", budget.EFFORT_KEY: "high"})
    empty = tmp_path / "no-project"
    empty.mkdir()
    for args, expected in (([option, "--project-root", str(b)], of_b), ([option], of_a),
                           ([option, "--project-root", str(empty)], of_none),
                           ([option, "--project-root", ""], of_none)):
        proc = _cli(a, *args)
        assert (proc.returncode, proc.stdout.strip()) == (0, expected), (args, proc.stderr)


@pytest.mark.parametrize("values,window", [({WARN: "250000"}, 250_000), ({}, 400_000), ({HARD: "650000"}, 400_000)])
def test_with_the_precompact_entry_the_window_is_the_warn_value_of_the_project(tmp_path, values, window):
    root = _project(tmp_path, "proj-a", values)
    (tmp_path / "settings.json").write_text(
        json.dumps({"hooks": {"PreCompact": [{"hooks": [guard_install.guard_hook()]}]}}))
    for option, expected in (("--compact-window", str(window)),
                             ("--claude-settings", f'{{"autoCompactWindow":{window}}}')):
        proc = subprocess.run([sys.executable, str(BUDGET), option, "--project-root", str(root)], text=True,
                              capture_output=True, env=_env({"CLAUDE_CONFIG_DIR": str(tmp_path)}))
        assert (proc.returncode, proc.stdout, proc.stderr) == (0, expected + "\n", "")


@pytest.mark.parametrize("args", [
    ["--effort", "--project-root"], ["--project-root", "--effort"], ["--project-root", "/x"],
    ["--bogus", "--project-root", "/x"], ["t.jsonl", "--project-root", "/x"],
])
def test_a_wrong_project_root_call_is_the_usage_line(tmp_path, args):
    proc = _cli(tmp_path, *args)
    assert (proc.returncode, proc.stdout) == (2, "")
    assert proc.stderr.startswith("usage: t0_context_budget.py")
