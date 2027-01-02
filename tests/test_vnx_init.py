#!/usr/bin/env python3
"""Tests for VNX Init — Python-led init/bootstrap orchestrator (PR-1).

Tests the unified init flow: runtime layout, config, skills, terminals,
hooks, database init, and intelligence import. Validates both main-repo
and worktree path handling.
"""

import json
import argparse
import os
import plistlib
import re
import sqlite3
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

SCRIPT_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPT_DIR / "lib"))
sys.path.insert(0, str(SCRIPT_DIR))

import release_tree_support as rt
from coordination_db import init_schema
from dispatch_start import ATTEMPT_UNREADABLE, read_attempt_state
from vnx_init import (
    PASS, SKIP, FAIL,
    init_runtime_db,
    StepResult,
    ensure_runtime_layout,
    write_profiles,
    write_config,
    bootstrap_hooks,
    bootstrap_skills,
    bootstrap_terminals,
    init_db,
    intelligence_import,
    run_init,
    _refresh_registry_files,
    RegistryCopyError,
)


@pytest.fixture(autouse=True)
def _own_sys_path(monkeypatch):
    monkeypatch.setattr(sys, "path", sys.path[:])  # init adds the folders of the engine it runs


@pytest.fixture
def daily_metrics_init(tmp_path, monkeypatch):
    from vnx_cli.commands import init_cmd
    from launchd_test_support import make_central_engine

    project = tmp_path / "project"
    project.mkdir()
    store = tmp_path / "project-store"
    home = tmp_path / "home"
    home.mkdir()
    engine = make_central_engine(tmp_path / "engine", real_scripts=SCRIPT_DIR)
    for name in ("templates", "schemas"):
        (engine / name).symlink_to(SCRIPT_DIR.parent / name, target_is_directory=True)
    monkeypatch.setattr(init_cmd._engine, "engine_root", lambda: engine)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("HOME", str(tmp_path / "account-home"))
    monkeypatch.setattr(init_cmd._engine, "resolve_data_root", lambda _: store)
    calls = []
    real_run = subprocess.run

    def run(cmd, **kwargs):
        if cmd[0] == "launchctl":
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    args = argparse.Namespace(project_dir=str(project), project_id="new-project", force=True)
    return init_cmd, args, store, home, calls


def test_init_prepares_daily_metrics_definition(daily_metrics_init):
    init_cmd, args, store, home, calls = daily_metrics_init
    assert init_cmd.vnx_init(args) == 0
    import guard_install
    assert guard_install.home_dir() == home.parent / "account-home", "init looked for accounts outside the stand-in home"
    definition = store / "launchd/com.vnx.daily-metrics.new-project.plist"
    assert definition.is_file(), "init did not prepare the required job"
    text = definition.read_text()
    assert "${" not in text
    assert plistlib.loads(text.encode())["Label"] == "com.vnx.daily-metrics.new-project"
    assert not list((home / "Library/LaunchAgents").glob("com.vnx.daily-metrics*"))
    assert not any("daily-metrics" in str(cmd) for cmd in calls)
    assert len([cmd for cmd in calls if cmd[1] == "load"]) == 4


def test_init_seeds_daily_metrics_never_measured(daily_metrics_init):
    init_cmd, args, store, _, _ = daily_metrics_init
    assert init_cmd.vnx_init(args) == 0
    beacon = store / "state/health/daily_metrics.json"
    assert beacon.is_file(), "init did not seed the required beacon"
    data = json.loads(beacon.read_text())
    assert data["status"] == "fail"
    assert data["details"] == {"project_id": "new-project", "reason": "never_measured"}
    assert data["expected_interval_seconds"] == 36 * 3600
    from health_beacon import beacon_summary
    row = beacon_summary(store)["beacons"]["daily_metrics"]
    assert row["health"] == "fail" and row["reason"] == "never_measured"
    assert row["project_id"] == "new-project"


@pytest.mark.parametrize("launchd", [True, False])
def test_init_tells_the_user_about_the_nightly_job(daily_metrics_init, capsys, monkeypatch, launchd):
    init_cmd, args, _, _, _ = daily_metrics_init
    monkeypatch.setattr(init_cmd, "_has_launchd", lambda: launchd, raising=False)
    assert init_cmd.vnx_init(args) == 0
    captured = capsys.readouterr()
    output = captured.out + captured.err
    for private in ("Vincent", "~/Business", "operating session", "Operating request"):
        assert private not in output
    note = output[output.lower().index("nightly measurement"):output.index("Installing launchd agents")]
    assert len(note.strip().splitlines()) <= 5
    label = "com.vnx.daily-metrics.new-project"
    commands = (
        "vnx daily-metrics install --project-id new-project",
        f"launchctl list | grep {label}",
        f"launchctl bootout gui/$(id -u)/{label}",
    )
    assert all((command in note) is launchd for command in commands)
    assert ("not available on this system yet" in note) is not launchd
    assert ("launchctl" in note) is launchd


def test_init_t0_file_names_the_tracks_plan_and_known_commands(daily_metrics_init):
    from cli_invocations import KNOWN_SUBCOMMANDS

    init_cmd, args, _, _, _ = daily_metrics_init
    assert init_cmd.vnx_init(args) == 0
    text = (Path(args.project_dir) / ".claude/terminals/T0/CLAUDE.md").read_text()
    assert "FEATURE_PLAN" not in text and "t0_role_audit" not in text
    assert "vnx horizon list" in text and "vnx horizon add " in text
    used = re.findall(r"(?:`|^)vnx ([a-z][a-z-]*)", text, re.MULTILINE)
    assert used and set(used) <= set(KNOWN_SUBCOMMANDS)


@pytest.mark.parametrize("existing", ["measured", "corrupt"])
def test_init_preserves_daily_metrics_evidence(daily_metrics_init, existing):
    init_cmd, args, store, _, _ = daily_metrics_init
    assert init_cmd.vnx_init(args) == 0
    path = store / "state/health/daily_metrics.json"
    if existing == "measured":
        from health_beacon import HealthBeacon
        HealthBeacon(store / "state", "daily_metrics").heartbeat_strict("ok")
    else:
        path.write_text("{")
    original = path.read_bytes()
    assert init_cmd.vnx_init(args) == 0
    assert path.read_bytes() == original


@pytest.mark.parametrize("project_id", ["..", "/absolute", "bad/id", ""])
def test_daily_metrics_preparation_refuses_invalid_id(daily_metrics_init, project_id):
    init_cmd, args, store, _, calls = daily_metrics_init
    with pytest.raises(RuntimeError, match="project id"):
        init_cmd._prepare_daily_metrics(
            str(init_cmd._engine.engine_root()), project_id, Path(args.project_dir), store
        )
    assert not store.exists() and not calls


@pytest.mark.parametrize("failure", ["missing_template", "placeholder", "beacon_stat", "write"])
def test_daily_metrics_preparation_failure_aborts_init(daily_metrics_init, monkeypatch, capsys, failure):
    init_cmd, args, store, _, _ = daily_metrics_init
    read_text, stat, atomic_write = Path.read_text, Path.stat, init_cmd._atomic_write

    def read(path, *a, **kw):
        if path.name == "com.vnx.daily-metrics.plist":
            if failure == "missing_template":
                raise FileNotFoundError("missing daily-metrics template")
            if failure == "placeholder":
                return read_text(path, *a, **kw) + "${UNKNOWN}"
        return read_text(path, *a, **kw)

    def probe(path, *a, **kw):
        if failure == "beacon_stat" and path.name == "daily_metrics.json":
            raise PermissionError("cannot inspect beacon")
        return stat(path, *a, **kw)

    def write(path, *a, **kw):
        if failure == "write" and path.name == "daily_metrics.json":
            raise PermissionError("cannot write beacon")
        return atomic_write(path, *a, **kw)

    monkeypatch.setattr(Path, "read_text", read)
    monkeypatch.setattr(Path, "stat", probe)
    monkeypatch.setattr(init_cmd, "_atomic_write", write)
    assert init_cmd.vnx_init(args) == 1
    captured = capsys.readouterr()
    assert "scaffold write refused" in captured.err
    assert "Nightly measurement" not in captured.out


@pytest.mark.parametrize("relative", ["launchd", "state/health/daily_metrics.json", "state/health/daily_metrics.json.lock"])
def test_daily_metrics_preparation_refuses_symlink(daily_metrics_init, relative, capsys):
    init_cmd, args, store, home, _ = daily_metrics_init
    target = store / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.symlink_to(home)
    assert init_cmd.vnx_init(args) == 1
    assert "symlink" in capsys.readouterr().err
    assert not list(home.iterdir())


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def vnx_env(tmp_path, monkeypatch):
    """Create a minimal VNX project structure with paths dict."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    project_root = tmp_path / "project"
    project_root.mkdir()
    vnx_home = tmp_path / "vnx-system"
    vnx_home.mkdir()
    data_dir = project_root / ".vnx-data"

    # Create VNX_HOME structure
    (vnx_home / "skills").mkdir()
    (vnx_home / "skills" / "test-skill").mkdir()
    (vnx_home / "skills" / "test-skill" / "SKILL.md").write_text("# Test skill\n")
    (vnx_home / "skills" / "skills.yaml").write_text("skills:\n  test-skill:\n    name: \"@test-skill\"\n")
    (vnx_home / "templates" / "terminals").mkdir(parents=True)
    for tid in ["T0", "T1", "T2", "T3"]:
        (vnx_home / "templates" / "terminals" / f"{tid}.md").write_text(f"# {tid}\n")
    (vnx_home / "hooks").mkdir()
    (vnx_home / "hooks" / "sessionstart.sh").write_text("#!/bin/bash\necho ok\n")
    (vnx_home / "schemas").mkdir()
    (vnx_home / "schemas" / "quality_intelligence.sql").write_text(
        "CREATE TABLE IF NOT EXISTS test_table (id INTEGER PRIMARY KEY);\n"
        "CREATE TABLE IF NOT EXISTS t2 (id INTEGER);\n"
        "CREATE TABLE IF NOT EXISTS t3 (id INTEGER);\n"
        "CREATE TABLE IF NOT EXISTS t4 (id INTEGER);\n"
        "CREATE TABLE IF NOT EXISTS t5 (id INTEGER);\n"
        "CREATE TABLE IF NOT EXISTS t6 (id INTEGER);\n"
        "CREATE TABLE IF NOT EXISTS t7 (id INTEGER);\n"
        "CREATE TABLE IF NOT EXISTS t8 (id INTEGER);\n"
        "CREATE TABLE IF NOT EXISTS t9 (id INTEGER);\n"
        "CREATE TABLE IF NOT EXISTS t10 (id INTEGER);\n"
        "CREATE TABLE IF NOT EXISTS t11 (id INTEGER);\n"
    )

    paths = {
        "PROJECT_ROOT": str(project_root),
        "VNX_HOME": str(vnx_home),
        "VNX_DATA_DIR": str(data_dir),
        "VNX_STATE_DIR": str(data_dir / "state"),
        "VNX_DISPATCH_DIR": str(data_dir / "dispatches"),
        "VNX_LOGS_DIR": str(data_dir / "logs"),
        "VNX_PIDS_DIR": str(data_dir / "pids"),
        "VNX_LOCKS_DIR": str(data_dir / "locks"),
        "VNX_REPORTS_DIR": str(data_dir / "unified_reports"),
        "VNX_DB_DIR": str(data_dir / "database"),
        "VNX_CANONICAL_ROOT": str(vnx_home),
        "VNX_SKILLS_DIR": str(project_root / ".claude" / "skills"),
        "VNX_INTELLIGENCE_DIR": str(vnx_home / ".vnx-intelligence"),
    }
    return paths


# ---------------------------------------------------------------------------
# Runtime layout tests
# ---------------------------------------------------------------------------

class TestEnsureRuntimeLayout:
    def test_creates_all_directories(self, vnx_env):
        result = ensure_runtime_layout(vnx_env)
        assert result.status == PASS

        for key in ["VNX_DATA_DIR", "VNX_STATE_DIR", "VNX_LOGS_DIR",
                     "VNX_PIDS_DIR", "VNX_LOCKS_DIR", "VNX_REPORTS_DIR", "VNX_DB_DIR"]:
            assert Path(vnx_env[key]).is_dir(), f"{key} should exist"

        dispatch_dir = Path(vnx_env["VNX_DISPATCH_DIR"])
        for sub in ["pending", "active", "completed", "rejected", "failed"]:
            assert (dispatch_dir / sub).is_dir()

    def test_idempotent(self, vnx_env):
        ensure_runtime_layout(vnx_env)
        result = ensure_runtime_layout(vnx_env)
        assert result.status == SKIP


# ---------------------------------------------------------------------------
# Profiles tests
# ---------------------------------------------------------------------------

class TestWriteProfiles:
    def test_creates_profiles(self, vnx_env):
        ensure_runtime_layout(vnx_env)
        result = write_profiles(vnx_env)
        assert result.status == PASS

        profiles_dir = Path(vnx_env["VNX_DATA_DIR"]) / "profiles"
        assert (profiles_dir / "claude-only.env").exists()
        assert (profiles_dir / "claude-codex.env").exists()
        assert (profiles_dir / "claude-gemini.env").exists()
        assert (profiles_dir / "full-multi.env").exists()

    def test_idempotent(self, vnx_env):
        ensure_runtime_layout(vnx_env)
        write_profiles(vnx_env)
        result = write_profiles(vnx_env)
        assert result.status == SKIP


# ---------------------------------------------------------------------------
# Config tests
# ---------------------------------------------------------------------------

class TestWriteConfig:
    def test_creates_config(self, vnx_env):
        result = write_config(vnx_env)
        assert result.status == PASS
        config = Path(vnx_env["PROJECT_ROOT"]) / ".vnx" / "config.yml"
        assert config.exists()
        content = config.read_text()
        assert vnx_env["PROJECT_ROOT"] in content
        assert vnx_env["VNX_HOME"] in content

    def test_skips_existing(self, vnx_env):
        write_config(vnx_env)
        result = write_config(vnx_env)
        assert result.status == SKIP


# ---------------------------------------------------------------------------
# Skills tests
# ---------------------------------------------------------------------------

class TestBootstrapHooks:
    def test_a_read_only_hook_of_an_earlier_release_is_replaced(self, vnx_env):
        hook = Path(vnx_env["PROJECT_ROOT"]) / ".claude" / "hooks" / "sessionstart.sh"
        hook.parent.mkdir(parents=True)
        hook.write_text("old\n")
        hook.chmod(0o555)  # what `vnx bootstrap-hooks` up to 1.16.0 left behind
        bootstrap_hooks(vnx_env)
        assert hook.read_text() == "#!/bin/bash\necho ok\n"
        assert os.access(hook, os.W_OK | os.X_OK)


class TestBootstrapSkills:
    @pytest.mark.parametrize("rsync", [True, False])
    def test_copies_of_a_read_only_release_are_writable_and_repaired(self, vnx_env, monkeypatch, rsync):
        if not rsync:
            monkeypatch.setattr(shutil, "which", lambda _: None)
        home, project = Path(vnx_env["VNX_HOME"]), Path(vnx_env["PROJECT_ROOT"])
        rt.lock(home)
        before = rt.modes(home)
        skills, terminals = project / ".claude" / "skills", project / ".claude" / "terminals"
        try:
            for _ in range(2):
                assert bootstrap_skills(vnx_env).status == PASS
                bootstrap_terminals(vnx_env, force=True)
                assert rt.read_only(skills) == rt.read_only(terminals) == []
                rt.lock(skills)  # what an earlier version left behind
                (terminals / "T0" / "CLAUDE.md").chmod(0o444)
            assert bootstrap_skills(vnx_env).status == PASS
            bootstrap_terminals(vnx_env)
            assert rt.read_only(skills) == rt.read_only(terminals) == []
            assert rt.modes(home) == before
            rt.checkout_gives_the_other_text(project, skills / "test-skill" / "SKILL.md")
        finally:
            rt.unlock(home)
            rt.unlock(project)

    def test_copies_skills(self, vnx_env):
        result = bootstrap_skills(vnx_env)
        assert result.status == PASS

        skills_dir = Path(vnx_env["PROJECT_ROOT"]) / ".claude" / "skills"
        assert skills_dir.is_dir()
        assert (skills_dir / "test-skill" / "SKILL.md").exists()

    def test_copies_top_level_registry_file(self, vnx_env):
        """OI-624 regression: bootstrap_skills must copy skills.yaml alongside
        the per-skill dirs, not just the dirs themselves — `vnx doctor` reads
        the registry from the target root."""
        result = bootstrap_skills(vnx_env)
        assert result.status == PASS

        skills_dir = Path(vnx_env["PROJECT_ROOT"]) / ".claude" / "skills"
        registry = skills_dir / "skills.yaml"
        assert registry.is_file(), "skills.yaml missing from fresh-install target"
        shipped_registry = Path(vnx_env["VNX_HOME"]) / "skills" / "skills.yaml"
        assert registry.read_text() == shipped_registry.read_text()

    def test_refreshes_stale_registry_file(self, vnx_env):
        """The registry is copy-if-missing, unlike canon skill dirs: an existing
        target/skills.yaml is a MIXED file (canon + project extensions per
        ADR-032) and must be preserved byte-for-byte, not clobbered."""
        skills_dir = Path(vnx_env["PROJECT_ROOT"]) / ".claude" / "skills"
        skills_dir.mkdir(parents=True)
        (skills_dir / "skills.yaml").write_text("skills: {}\n# STALE\n")

        result = bootstrap_skills(vnx_env)
        assert result.status == PASS

        preserved = (skills_dir / "skills.yaml").read_text()
        assert preserved == "skills: {}\n# STALE\n"

    def test_preserves_project_extension_entry_in_registry(self, vnx_env):
        """Regression: a consumer's project-specific skill registration in an
        existing target skills.yaml must survive bootstrap_skills byte-identical."""
        skills_dir = Path(vnx_env["PROJECT_ROOT"]) / ".claude" / "skills"
        skills_dir.mkdir(parents=True)
        existing = (
            "skills:\n"
            "  test-skill:\n"
            "    name: \"@test-skill\"\n"
            "  my-project-skill:\n"
            "    name: \"@my-project-skill\"\n"
            "    description: \"Project-specific extension, not shipped canon\"\n"
        )
        (skills_dir / "skills.yaml").write_text(existing)

        result = bootstrap_skills(vnx_env)
        assert result.status == PASS

        assert (skills_dir / "skills.yaml").read_text() == existing

    def test_seeds_missing_registry_from_canon(self, vnx_env):
        """A genuinely missing target registry is seeded from shipped canon."""
        result = bootstrap_skills(vnx_env)
        assert result.status == PASS

        skills_dir = Path(vnx_env["PROJECT_ROOT"]) / ".claude" / "skills"
        shipped_registry = Path(vnx_env["VNX_HOME"]) / "skills" / "skills.yaml"
        assert (skills_dir / "skills.yaml").read_text() == shipped_registry.read_text()

    def test_reseeds_zero_byte_registry_from_canon(self, vnx_env):
        """OI-660: a zero-byte target skills.yaml is corrupt, not a mixed-file to
        preserve — it must be re-seeded from shipped canon, not survive bootstrap."""
        skills_dir = Path(vnx_env["PROJECT_ROOT"]) / ".claude" / "skills"
        skills_dir.mkdir(parents=True)
        (skills_dir / "skills.yaml").write_text("")

        result = bootstrap_skills(vnx_env)
        assert result.status == PASS

        shipped_registry = Path(vnx_env["VNX_HOME"]) / "skills" / "skills.yaml"
        assert (skills_dir / "skills.yaml").read_text() == shipped_registry.read_text()

    def test_refuses_registry_symlink_destination(self, vnx_env):
        """A target/skills.yaml symlink pointing outside the project must be
        refused, not followed and written through."""
        skills_dir = Path(vnx_env["PROJECT_ROOT"]) / ".claude" / "skills"
        skills_dir.mkdir(parents=True)

        outside_target = Path(vnx_env["PROJECT_ROOT"]).parent / "outside-secret.yaml"
        outside_target.write_text("do-not-touch\n")
        (skills_dir / "skills.yaml").symlink_to(outside_target)

        result = bootstrap_skills(vnx_env)
        assert result.status == FAIL
        assert "symlink" in result.message.lower()
        assert outside_target.read_text() == "do-not-touch\n"

    def test_fails_loud_on_missing_shipped_registry(self, vnx_env):
        """A missing shipped skills.yaml must fail the step, not silently copy 0 files."""
        shipped_registry = Path(vnx_env["VNX_HOME"]) / "skills" / "skills.yaml"
        shipped_registry.unlink()

        result = bootstrap_skills(vnx_env)
        assert result.status == FAIL
        assert "registry" in result.message.lower()

    def test_registry_copy_is_atomic(self, vnx_env, monkeypatch):
        """A failure mid-copy must never leave a partially-written registry file
        at the destination — the temp file is discarded, not renamed into place."""
        import vnx_init as vnx_init_mod

        def _boom(*args, **kwargs):
            raise OSError("simulated mid-copy failure")

        monkeypatch.setattr(vnx_init_mod.shutil, "copystat", _boom)

        result = bootstrap_skills(vnx_env)
        assert result.status == FAIL

        skills_dir = Path(vnx_env["PROJECT_ROOT"]) / ".claude" / "skills"
        assert not (skills_dir / "skills.yaml").exists(), \
            "destination must not exist after a failed atomic write"
        leftover_tmp = [
            p for p in skills_dir.iterdir()
            if p.name.startswith(".skills.yaml.")
        ]
        assert not leftover_tmp, f"temp file(s) left behind: {leftover_tmp}"

    def test_mirror_dir_seeds_missing_registry(self, vnx_env):
        """Multi-provider mirror targets (.agents/skills, .gemini/skills) use the
        same _refresh_registry_files helper as .claude/skills — a missing mirror
        registry is seeded from canon."""
        mirror_dir = Path(vnx_env["PROJECT_ROOT"]) / ".agents" / "skills"
        mirror_dir.mkdir(parents=True)
        shipped = Path(vnx_env["VNX_HOME"]) / "skills"

        copied, preserved = _refresh_registry_files(shipped, mirror_dir)
        assert copied == 1
        assert preserved == 0
        assert (mirror_dir / "skills.yaml").read_text() == (shipped / "skills.yaml").read_text()

    def test_mirror_dir_preserves_existing_registry(self, vnx_env):
        """A mirror target (.gemini/skills) with its own existing skills.yaml
        (e.g. a prior sync, or a provider-specific extension) is never clobbered."""
        mirror_dir = Path(vnx_env["PROJECT_ROOT"]) / ".gemini" / "skills"
        mirror_dir.mkdir(parents=True)
        (mirror_dir / "skills.yaml").write_text("skills:\n  gemini-only-skill: {}\n")
        shipped = Path(vnx_env["VNX_HOME"]) / "skills"

        copied, preserved = _refresh_registry_files(shipped, mirror_dir)
        assert copied == 0
        assert preserved == 1
        assert (mirror_dir / "skills.yaml").read_text() == "skills:\n  gemini-only-skill: {}\n"

    def test_refreshes_stale_canon_skill_and_preserves_project_skill(self, vnx_env):
        """Pre-existing target dir: canon skill refreshes, project skill is untouched."""
        skills_dir = Path(vnx_env["PROJECT_ROOT"]) / ".claude" / "skills"
        skills_dir.mkdir(parents=True)

        # Stale canon skill: shares a name with the shipped skill but drifted content.
        stale = skills_dir / "test-skill"
        stale.mkdir()
        (stale / "SKILL.md").write_text("# STALE drifted content\n")

        # Project-authored skill: name not present in the shipped canon set.
        project_skill = skills_dir / "my-project-skill"
        project_skill.mkdir()
        (project_skill / "SKILL.md").write_text("# My project skill\n")
        (project_skill / "notes.txt").write_text("keep me\n")

        result = bootstrap_skills(vnx_env)
        assert result.status == PASS

        shipped_content = (Path(vnx_env["VNX_HOME"]) / "skills" / "test-skill" / "SKILL.md").read_text()
        refreshed_content = (skills_dir / "test-skill" / "SKILL.md").read_text()
        assert refreshed_content == shipped_content
        assert "STALE" not in refreshed_content

        assert (project_skill / "SKILL.md").read_text() == "# My project skill\n"
        assert (project_skill / "notes.txt").read_text() == "keep me\n"

    def test_honors_skip_sync_marker_on_target(self, vnx_env):
        """A target skill carrying .vnx-skip-sync is never overwritten, even on a canon name."""
        skills_dir = Path(vnx_env["PROJECT_ROOT"]) / ".claude" / "skills"
        skills_dir.mkdir(parents=True)

        pinned = skills_dir / "test-skill"
        pinned.mkdir()
        (pinned / "SKILL.md").write_text("# Locally pinned, do not sync\n")
        (pinned / ".vnx-skip-sync").write_text("")

        result = bootstrap_skills(vnx_env)
        assert result.status == PASS
        assert (pinned / "SKILL.md").read_text() == "# Locally pinned, do not sync\n"

    def test_removes_stale_symlink(self, vnx_env):
        skills_dir = Path(vnx_env["PROJECT_ROOT"]) / ".claude" / "skills"
        skills_dir.parent.mkdir(parents=True, exist_ok=True)
        skills_dir.symlink_to("/nonexistent")
        result = bootstrap_skills(vnx_env)
        assert result.status == PASS
        assert not skills_dir.is_symlink()
        assert (skills_dir / "test-skill" / "SKILL.md").exists()

    def test_fails_on_missing_shipped(self, vnx_env):
        import shutil
        shutil.rmtree(str(Path(vnx_env["VNX_HOME"]) / "skills"))
        result = bootstrap_skills(vnx_env)
        assert result.status == FAIL

    def test_worktree_bootstrap_stays_local(self, vnx_env, tmp_path):
        canonical_root = Path(vnx_env["VNX_HOME"])
        worktree_root = tmp_path / "worktree-project"
        worktree_root.mkdir()

        wt_paths = dict(vnx_env)
        wt_paths["PROJECT_ROOT"] = str(worktree_root)
        wt_paths["VNX_DATA_DIR"] = str(worktree_root / ".vnx-data")
        wt_paths["VNX_STATE_DIR"] = str(worktree_root / ".vnx-data" / "state")
        wt_paths["VNX_DISPATCH_DIR"] = str(worktree_root / ".vnx-data" / "dispatches")
        wt_paths["VNX_LOGS_DIR"] = str(worktree_root / ".vnx-data" / "logs")
        wt_paths["VNX_PIDS_DIR"] = str(worktree_root / ".vnx-data" / "pids")
        wt_paths["VNX_LOCKS_DIR"] = str(worktree_root / ".vnx-data" / "locks")
        wt_paths["VNX_REPORTS_DIR"] = str(worktree_root / ".vnx-data" / "unified_reports")
        wt_paths["VNX_DB_DIR"] = str(worktree_root / ".vnx-data" / "database")
        wt_paths["VNX_SKILLS_DIR"] = str(worktree_root / ".claude" / "skills")

        result = bootstrap_skills(wt_paths)

        assert result.status == PASS
        assert (worktree_root / ".claude" / "skills" / "test-skill" / "SKILL.md").exists()
        assert not (canonical_root / ".claude" / "skills").exists()


# ---------------------------------------------------------------------------
# Terminals tests
# ---------------------------------------------------------------------------

class TestBootstrapTerminals:
    def test_creates_terminals(self, vnx_env):
        result = bootstrap_terminals(vnx_env)
        assert result.status == PASS

        terminals_dir = Path(vnx_env["PROJECT_ROOT"]) / ".claude" / "terminals"
        for tid in ["T0", "T1", "T2", "T3"]:
            assert (terminals_dir / tid / "CLAUDE.md").exists()
            assert (terminals_dir / tid / ".mcp.json").exists()

    def test_skips_existing(self, vnx_env):
        bootstrap_terminals(vnx_env)
        result = bootstrap_terminals(vnx_env)
        assert result.status == SKIP

    def test_force_overwrites(self, vnx_env):
        bootstrap_terminals(vnx_env)
        # Modify a file
        t0_md = Path(vnx_env["PROJECT_ROOT"]) / ".claude" / "terminals" / "T0" / "CLAUDE.md"
        t0_md.write_text("modified")

        result = bootstrap_terminals(vnx_env, force=True)
        assert result.status == PASS
        assert t0_md.read_text() == "# T0\n"

    def test_custom_terminal_ids(self, vnx_env):
        result = bootstrap_terminals(vnx_env, terminal_ids=["T0", "T2"])
        assert result.status == PASS
        terminals_dir = Path(vnx_env["PROJECT_ROOT"]) / ".claude" / "terminals"
        assert (terminals_dir / "T0" / "CLAUDE.md").exists()
        assert (terminals_dir / "T2" / "CLAUDE.md").exists()
        assert not (terminals_dir / "T1" / "CLAUDE.md").exists()

    def test_mcp_json_created(self, vnx_env):
        bootstrap_terminals(vnx_env)

        mcp_file = Path(vnx_env["PROJECT_ROOT"]) / ".claude" / "terminals" / "T0" / ".mcp.json"
        assert mcp_file.exists()
        mcp_data = json.loads(mcp_file.read_text())
        assert "mcpServers" in mcp_data


# ---------------------------------------------------------------------------
# Init-DB tests
# ---------------------------------------------------------------------------

class TestInitDb:
    def test_creates_db(self, vnx_env):
        ensure_runtime_layout(vnx_env)
        result = init_db(vnx_env)
        assert result.status == PASS

        db_path = Path(vnx_env["VNX_STATE_DIR"]) / "quality_intelligence.db"
        assert db_path.exists()

    def test_corrupt_database_is_a_failure(self, vnx_env):
        ensure_runtime_layout(vnx_env)
        db_path = Path(vnx_env["VNX_STATE_DIR"]) / "quality_intelligence.db"
        db_path.write_bytes(b"not a sqlite database")
        result = init_db(vnx_env)
        assert result.status == FAIL
        assert "not a database" in result.message

    def test_skips_missing_schema(self, vnx_env):
        ensure_runtime_layout(vnx_env)
        schema = Path(vnx_env["VNX_HOME"]) / "schemas" / "quality_intelligence.sql"
        schema.unlink()
        result = init_db(vnx_env)
        assert result.status == SKIP


# ---------------------------------------------------------------------------
# Runtime database (OI-3809)
# ---------------------------------------------------------------------------

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def real_paths(vnx_env, tmp_path, monkeypatch):
    """An empty project driven by this checkout's bin/vnx, all state under tmp_path."""
    for key in [k for k in os.environ if k.startswith("VNX_") or k == "PROJECT_ROOT"]:
        monkeypatch.delenv(key)
    monkeypatch.setenv("VNX_DATA_HOME", str(tmp_path / "data-home"))
    # Without it bin/vnx takes this checkout as the project and patches files here.
    monkeypatch.setenv("VNX_PROJECT_ROOT", vnx_env["PROJECT_ROOT"])
    monkeypatch.chdir(tmp_path)
    data = tmp_path / "data-home" / "project"
    paths = {**vnx_env, "VNX_HOME": str(REPO), "VNX_CANONICAL_ROOT": str(tmp_path),
             "VNX_INTELLIGENCE_DIR": str(tmp_path / "intelligence"), "VNX_DATA_DIR": str(data)}
    for key, name in (("STATE", "state"), ("DISPATCH", "dispatches"), ("LOGS", "logs"),
                      ("PIDS", "pids"), ("LOCKS", "locks"), ("REPORTS", "unified_reports"),
                      ("DB", "database")):
        paths[f"VNX_{key}_DIR"] = str(data / name)
    return paths


def _stand_in_vnx(paths: dict) -> Path:
    """A bin/vnx that records its arguments, ends with 0 and writes no database."""
    binary = Path(paths["VNX_HOME"]) / "bin" / "vnx"
    binary.parent.mkdir()
    calls = binary.parent / "calls"
    binary.write_text(f'#!/usr/bin/env bash\necho "$@" >> "{calls}"\n')
    binary.chmod(0o755)
    return calls


def _runtime_store(paths: dict, columns: str) -> Path:
    db = Path(paths["VNX_STATE_DIR"]) / "runtime_coordination.db"
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(str(db))
    conn.execute(f"CREATE TABLE dispatches ({columns})")
    conn.close()
    return db


class TestInitRuntimeDb:
    @pytest.mark.parametrize("starter", [False, True])
    def test_new_project_can_start_a_dispatch(self, real_paths, starter):
        results = run_init(real_paths, skip_hooks=True, starter=starter)

        step = next((r for r in results if r.name == "runtime-db"), None)
        assert step is not None and step.status == PASS, step
        names = [r.name for r in results]
        assert names.index("runtime-db") == names.index("init-db") + 1
        db = Path(real_paths["VNX_STATE_DIR"]) / "runtime_coordination.db"
        conn = sqlite3.connect(str(db))
        columns = {row[1] for row in conn.execute("PRAGMA table_info(dispatches)")}
        conn.close()
        assert "project_id" in columns
        state = read_attempt_state(real_paths["VNX_STATE_DIR"], "project", "dlv-new")
        assert state.status != ATTEMPT_UNREADABLE, state.detail

    def test_base_schema_alone_is_unreadable(self, tmp_path):
        init_schema(tmp_path / "state")
        state = read_attempt_state(tmp_path / "state", "project", "dlv-new")
        assert state.status == ATTEMPT_UNREADABLE

    def test_present_store_runs_no_command(self, vnx_env):
        calls = _stand_in_vnx(vnx_env)
        _runtime_store(vnx_env, "dispatch_id TEXT, project_id TEXT")
        assert init_runtime_db(vnx_env).status == SKIP
        assert not calls.exists()

    def test_store_without_project_id_is_left_alone(self, vnx_env):
        calls = _stand_in_vnx(vnx_env)
        db = _runtime_store(vnx_env, "dispatch_id TEXT")
        before = db.read_bytes()
        results = run_init(vnx_env, skip_hooks=True)
        assert results[-1].name == "runtime-db" and results[-1].status == FAIL
        assert "repair with: vnx migrate" in results[-1].message
        assert db.read_bytes() == before
        assert "migrate" not in (calls.read_text() if calls.exists() else "")

    def test_unreadable_store_is_a_failure(self, vnx_env):
        calls = _stand_in_vnx(vnx_env)
        db = _runtime_store(vnx_env, "project_id TEXT")
        db.write_bytes(b"not a sqlite database")
        result = init_runtime_db(vnx_env)
        assert result.status == FAIL and "cannot read" in result.message
        assert not calls.exists()

    def test_no_vnx_binary_is_a_skip(self, vnx_env):
        result = init_runtime_db(vnx_env)
        assert result.status == SKIP and "vnx binary" in result.message

    def test_command_that_writes_nothing_is_a_failure(self, vnx_env):
        calls = _stand_in_vnx(vnx_env)
        result = init_runtime_db(vnx_env)
        assert result.status == FAIL
        assert str(Path(vnx_env["VNX_STATE_DIR"]) / "runtime_coordination.db") in result.message
        assert "repair with: vnx migrate" in result.message
        assert calls.read_text() == f"migrate --project-dir {vnx_env['PROJECT_ROOT']}\n"


# ---------------------------------------------------------------------------
# Intelligence import tests
# ---------------------------------------------------------------------------

class TestIntelligenceImport:
    def test_skips_when_no_export_dir(self, vnx_env):
        result = intelligence_import(vnx_env)
        assert result.status == SKIP

    def test_skips_when_no_import_script(self, vnx_env):
        intel_dir = Path(vnx_env["VNX_INTELLIGENCE_DIR"]) / "db_export"
        intel_dir.mkdir(parents=True)
        result = intelligence_import(vnx_env)
        assert result.status == SKIP


# ---------------------------------------------------------------------------
# Full init flow tests
# ---------------------------------------------------------------------------

class TestRunInit:
    def test_full_init_flow(self, vnx_env):
        results = run_init(vnx_env, skip_hooks=True)

        # All steps should succeed or skip (not fail)
        for r in results:
            assert r.status in (PASS, SKIP), f"{r.name} failed: {r.message}"

        # Verify key artifacts exist
        project_root = Path(vnx_env["PROJECT_ROOT"])
        assert (project_root / ".vnx" / "config.yml").exists()
        assert (project_root / ".claude" / "skills" / "test-skill" / "SKILL.md").exists()
        assert (project_root / ".claude" / "terminals" / "T0" / "CLAUDE.md").exists()
        assert Path(vnx_env["VNX_STATE_DIR"]).is_dir()

    def test_invalid_identity_stops_before_intelligence_import(self, vnx_env):
        ensure_runtime_layout(vnx_env)
        (Path(vnx_env["VNX_DATA_DIR"]) / ".vnx-project-id").write_text("../invalid\n")
        results = run_init(vnx_env, skip_hooks=True)
        assert results[-1].name == "init-db" and results[-1].status == FAIL
        assert all(result.name != "intelligence-import" for result in results)

    def test_full_init_idempotent(self, vnx_env):
        run_init(vnx_env, skip_hooks=True)
        results = run_init(vnx_env, skip_hooks=True)

        # Second run should mostly skip
        skip_count = sum(1 for r in results if r.status == SKIP)
        assert skip_count >= 4, "Second run should skip most steps"

    def test_returns_failures_without_crashing(self, vnx_env):
        # Remove shipped skills to cause a failure
        import shutil
        shutil.rmtree(str(Path(vnx_env["VNX_HOME"]) / "skills"))

        results = run_init(vnx_env, skip_hooks=True)
        failed = [r for r in results if r.status == FAIL]
        assert len(failed) >= 1
        assert any("skills" in r.name.lower() or "skills" in r.message.lower()
                    for r in failed)


# ---------------------------------------------------------------------------
# Path handling tests (worktree simulation)
# ---------------------------------------------------------------------------

class TestWorktreePaths:
    def test_init_works_with_different_project_root(self, vnx_env, tmp_path):
        """Simulate a worktree by using a different project root."""
        wt_root = tmp_path / "worktree-project"
        wt_root.mkdir()
        wt_data = wt_root / ".vnx-data"

        wt_paths = dict(vnx_env)
        wt_paths["PROJECT_ROOT"] = str(wt_root)
        wt_paths["VNX_DATA_DIR"] = str(wt_data)
        wt_paths["VNX_STATE_DIR"] = str(wt_data / "state")
        wt_paths["VNX_DISPATCH_DIR"] = str(wt_data / "dispatches")
        wt_paths["VNX_LOGS_DIR"] = str(wt_data / "logs")
        wt_paths["VNX_PIDS_DIR"] = str(wt_data / "pids")
        wt_paths["VNX_LOCKS_DIR"] = str(wt_data / "locks")
        wt_paths["VNX_REPORTS_DIR"] = str(wt_data / "unified_reports")
        wt_paths["VNX_DB_DIR"] = str(wt_data / "database")
        wt_paths["VNX_SKILLS_DIR"] = str(wt_root / ".claude" / "skills")

        results = run_init(wt_paths, skip_hooks=True)

        # Key directories should be created under worktree root
        assert wt_data.is_dir()
        assert (wt_data / "state").is_dir()
        assert (wt_root / ".claude" / "terminals" / "T0" / "CLAUDE.md").exists()

        for r in results:
            assert r.status in (PASS, SKIP), f"{r.name} failed: {r.message}"


# ---------------------------------------------------------------------------
# A new project: one id and one store for init, stage and dispatch
# ---------------------------------------------------------------------------

class _Machine:
    """This checkout's bin/vnx, with home, projects and stores under tmp_path."""

    def __init__(self, base: Path):
        self.base = base = Path(tempfile.mkdtemp(dir=base))  # a late write remakes a removed home
        self.home = base / "home"
        self.home.mkdir()
        # A real CLI run, not a test-runner child; HOME under tmp_path keeps it isolated.
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("VNX_", "GIT_", "PYTEST_")) and k != "PROJECT_ROOT"}
        self.env["HOME"] = str(self.home)
        claude = base / "standin" / "claude"  # the door asks for a login before a dry run
        claude.parent.mkdir()
        claude.write_text('#!/bin/sh\necho \'{"loggedIn": true}\'\n')
        claude.chmod(0o755)
        self.env["PATH"] = f"{claude.parent}{os.pathsep}{self.env['PATH']}"

    def project(self, *parts: str) -> Path:
        root = self.base.joinpath(*parts).resolve()
        root.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(root)], check=True, env=self.env)
        return root

    def vnx(self, root: Path, *argv: str, **extra: str):
        return subprocess.run(
            [str(REPO / "bin" / "vnx"), *argv], cwd=root, capture_output=True, text=True,
            env={**self.env, "VNX_PROJECT_ROOT": str(root), **extra}, timeout=300,
        )


def _files(root: Path) -> dict:
    # A recorder in the background writes cli_invocations.ndjson after the command has returned.
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*"))
            if p.is_file() and ".git" not in p.parts and p.name != "cli_invocations.ndjson"}


@pytest.fixture
def machine(tmp_path):
    return _Machine(tmp_path)


class TestNewProjectIdentity:
    def test_init_stage_and_dispatch_share_one_store(self, machine):
        root = machine.project("p-alpha")
        init = machine.vnx(root, "init", "--operator")
        assert init.returncode == 0, init.stdout + init.stderr
        assert (root / ".vnx-project-id").read_text() == "p-alpha\n"
        store = machine.home / ".vnx-data" / "p-alpha"
        assert (store / "state" / "runtime_coordination.db").is_file()
        assert (store / "mode.json").is_file()
        assert not (root / ".vnx-data").exists()

        instruction = machine.base / "task.md"
        instruction.write_text("# Task\n\nSay what this project holds.\n")
        stage = machine.vnx(root, "dispatch", "stage", "--instruction", str(instruction),
                            "--dispatch-id", "first-one", "--role", "backend-developer",
                            "--slot", "T1")
        assert stage.returncode == 0, stage.stdout + stage.stderr
        assert (store / "dispatches" / "pending" / "first-one" / "dispatch-spec.json").is_file()

        fire = machine.vnx(root, "dispatch", "first-one", "--dry-run")
        output = fire.stdout + fire.stderr
        assert fire.returncode == 0, output
        assert "raw-file dispatch" not in output

        before = _files(store / "state"), (root / ".vnx-project-id").read_bytes()
        again = machine.vnx(root, "init", "--operator")
        assert again.returncode == 0, again.stdout + again.stderr
        assert (root / ".vnx-project-id").read_bytes() == before[1]
        assert set(before[0]) <= set(_files(store / "state"))
        assert [p.name for p in (machine.home / ".vnx-data").iterdir()] == ["p-alpha"]

    def test_id_from_environment_is_the_marker_and_migrate_accepts_it(self, machine):
        root = machine.project("p-gamma")
        init = machine.vnx(root, "init", VNX_PROJECT_ID="delta-id")
        assert init.returncode == 0, init.stdout + init.stderr
        assert (root / ".vnx-project-id").read_text() == "delta-id\n"
        store = machine.home / ".vnx-data" / "delta-id"
        assert (store / "state" / "runtime_coordination.db").is_file()
        assert not (root / ".vnx-data").exists()
        migrate = machine.vnx(root, "migrate", "--project-dir", str(root))
        assert migrate.returncode == 0, migrate.stdout + migrate.stderr

    def test_project_with_a_database_in_its_data_dir_does_not_move(self, machine):
        root = machine.project("p-own")
        subprocess.run(["git", "-C", str(root), "remote", "add", "origin",
                        "https://example.invalid/acme/p-own.git"], check=True, env=machine.env)
        local = root / ".vnx-data"
        first = machine.vnx(root, "init", VNX_DATA_DIR=str(local), VNX_DATA_DIR_EXPLICIT="1")
        assert first.returncode == 0, first.stdout + first.stderr
        (local / ".vnx-project-id").unlink()  # a database and no data marker
        init = machine.vnx(root, "init")
        assert init.returncode == 0, init.stdout + init.stderr
        assert not (root / ".vnx-project-id").exists()
        assert not (machine.home / ".vnx-data").exists()
        assert (root / ".vnx-data" / "mode.json").is_file()

    @pytest.mark.parametrize("leftover", ["mode.json", "state/cli_invocations.ndjson"])
    def test_data_dir_without_a_store_is_a_new_project(self, machine, leftover):
        root = machine.project("p-left")
        old = root / ".vnx-data" / leftover
        old.parent.mkdir(parents=True)
        old.write_text('{"mode": "operator"}\n')
        init = machine.vnx(root, "init")
        assert init.returncode == 0, init.stdout + init.stderr
        (machine.base / "task.md").write_text("# Task\n\nSay what this project holds.\n")
        stage = machine.vnx(root, "dispatch", "stage", "--instruction",
                            str(machine.base / "task.md"), "--dispatch-id", "first-one",
                            "--role", "backend-developer", "--slot", "T1")
        assert stage.returncode == 0, stage.stdout + stage.stderr
        assert (root / ".vnx-project-id").read_text() == "p-left\n"
        assert [p.name for p in (machine.home / ".vnx-data").iterdir()] == ["p-left"]
        assert (machine.home / ".vnx-data/p-left/dispatches/pending/first-one").is_dir()
        assert old.read_text().startswith('{"mode": "operator"}\n')  # the CLI log appends

    @pytest.mark.parametrize("folder, stored",
                             [("p-folder", False), ("p-folder", True), ("p-remote", True)])
    def test_git_remote_names_the_store(self, machine, folder, stored):
        root = machine.project(folder)
        subprocess.run(["git", "-C", str(root), "remote", "add", "origin",
                        "https://example.invalid/acme/p-remote.git"], check=True, env=machine.env)
        if stored:
            (machine.home / ".vnx-data" / "p-remote").mkdir(parents=True)
        init = machine.vnx(root, "init")
        assert init.returncode == 0, init.stdout + init.stderr
        assert "from the git remote: store" in init.stdout
        assert (root / ".vnx-project-id").read_text() == "p-remote\n"
        assert [p.name for p in (machine.home / ".vnx-data").iterdir()] == ["p-remote"]

    def test_fabric_inside_the_project_writes_mode_in_its_store(self, machine):
        root = machine.project("p-embed")
        for part in ("bin", "scripts", "vnx_cli", "schemas", "templates", "configs", "skills", "hooks"):
            shutil.copytree(REPO / part, root / ".vnx" / part,
                            ignore=shutil.ignore_patterns("__pycache__"))
        elsewhere = machine.project("p-elsewhere")  # as CI: run from another project
        (elsewhere / ".vnx-project-id").write_text("p-elsewhere\n")
        init = subprocess.run([str(root / ".vnx/bin/vnx"), "init"], cwd=elsewhere,
                              env=machine.env, capture_output=True, text=True, timeout=300)
        assert init.returncode == 0, init.stdout + init.stderr
        assert (machine.home / ".vnx-data" / "p-embed" / "mode.json").is_file()

    def test_second_folder_with_the_same_name_is_refused(self, machine):
        first = machine.project("one", "p-same")
        assert machine.vnx(first, "init").returncode == 0
        store = machine.home / ".vnx-data" / "p-same"
        second = machine.project("two", "p-same")
        stored, present = _files(store), _files(second)
        refused = machine.vnx(second, "init")
        assert refused.returncode == 1, refused.stdout + refused.stderr
        assert "VNX_PROJECT_ID=<id> vnx init" in refused.stderr
        assert (_files(store), _files(second)) == (stored, present)

    def test_one_step_writes_no_marker(self, machine):
        root = machine.project("p-step")
        step = machine.vnx(root, "init", "--step", "layout")
        assert step.returncode == 0, step.stdout + step.stderr
        assert not (root / ".vnx-project-id").exists()

    def test_migrate_that_fails_after_writing_a_store_is_a_failure(self, vnx_env):
        db = Path(vnx_env["VNX_STATE_DIR"]) / "runtime_coordination.db"
        binary = Path(vnx_env["VNX_HOME"]) / "bin" / "vnx"
        binary.parent.mkdir()
        schema = (f"import sqlite3; c = sqlite3.connect('{db}'); "
                  "c.execute('CREATE TABLE dispatches (project_id TEXT)'); c.commit()")
        binary.write_text(f'#!/usr/bin/env bash\nmkdir -p "{db.parent}"\n'
                          f'"{sys.executable}" -c "{schema}"\nexit 1\n')
        binary.chmod(0o755)
        result = init_runtime_db(vnx_env)
        assert db.is_file()
        assert result.status == FAIL and "migrate exit 1" in result.message

    def test_invalid_id_is_refused_before_any_write(self, machine):
        root = machine.project("p-bad")
        refused = machine.vnx(root, "init", VNX_PROJECT_ID="Bad Id")
        assert refused.returncode == 1, refused.stdout + refused.stderr
        assert "identity:" in refused.stderr
        assert not (root / ".vnx-project-id").exists()
        assert not (machine.home / ".vnx-data").exists()

    def test_failed_marker_write_frees_the_claimed_store(self, tmp_path, monkeypatch):
        import vnx_init
        from vnx_cli.commands import init_cmd

        root = tmp_path / "p-full"
        root.mkdir()
        monkeypatch.delenv("VNX_DATA_DIR_EXPLICIT", raising=False)
        monkeypatch.delenv("VNX_PROJECT_ID", raising=False)
        monkeypatch.setenv("VNX_DATA_HOME", str(tmp_path / "data-home"))
        monkeypatch.setattr(vnx_init, "resolve_paths", lambda: {"PROJECT_ROOT": str(root)})

        def full_disk(*_):
            raise OSError("no space left")

        monkeypatch.setattr(init_cmd, "_write_project_id_marker", full_disk)
        with pytest.raises(OSError, match="no space left"):
            vnx_init.claim_new_project_identity()
        assert not (tmp_path / "data-home" / "p-full").exists()


@pytest.mark.parametrize("repository", [False, True])
def test_init_next_steps_lead_with_git_only_without_a_work_tree(daily_metrics_init, capsys, repository):
    init_cmd, args, _store, _home, _calls = daily_metrics_init
    if repository:
        subprocess.run(["git", "init", "-q", args.project_dir], check=True)
    assert init_cmd.vnx_init(args) == 0
    steps = capsys.readouterr().out.split("Next steps:\n")[1]
    old = (
        "  1. Fill in .vnx/project.yml: what this project is for and how you see that it is done\n"
        "  2. `vnx doctor` says how far the project is\n"
        "  3. `vnx horizon add first-track 'First track' 'What is true when it is done' --plan-scope light`\n"
        "  4. Provision a signing key — see docs/governance/KEY_PROVISIONING.md\n"
    )
    if repository:
        assert steps == old
    else:
        assert steps.startswith("  0. ") and steps.endswith(old)
        advice = steps[:-len(old)]
        assert advice.index(".gitignore") < advice.index("     git init -b main\n") < advice.index("     git add -A\n")
        assert "private repository" in advice
        assert "     git remote add origin <url of your GitHub repository>\n" in advice
        assert not any("git add" in line and "git push" in line for line in advice.splitlines())
