#!/usr/bin/env python3
"""Tests for scripts/lib/store_integrity.py — the advisory pre-migration FK/integrity
check (Tier F, task #30). Reproduces the mission-control dangling-FK class in a fixture."""

from __future__ import annotations

import logging
import sqlite3
import subprocess
import sys
import types
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
_LIB = str(REPO_ROOT / "scripts" / "lib")
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)

from store_integrity import (  # noqa: E402
    StoreIntegrityError,
    check_store_integrity,
    preflight_or_report,
    strict_fk_enabled,
)
import config_store_db  # noqa: E402
import enforcement_profile  # noqa: E402
import store_integrity  # noqa: E402

KEY = "VNX_ENFORCEMENT_PROFILE"
PID = "proj-a"


@pytest.fixture(autouse=True)
def _clean_profile(monkeypatch):
    for name in (KEY, "VNX_OVERRIDE_ENFORCEMENT_PROFILE", "VNX_PROJECT_ID"):
        monkeypatch.delenv(name, raising=False)
    store_integrity._WARNED_PROJECT_ROW.clear()
    enforcement_profile._LOGGED.clear()


def _make_clean_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE tracks (track_id TEXT PRIMARY KEY);
        CREATE TABLE deps (
            id INTEGER PRIMARY KEY,
            from_track TEXT REFERENCES tracks(track_id)
        );
        INSERT INTO tracks VALUES ('t1');
        INSERT INTO deps (from_track) VALUES ('t1');
        """
    )
    conn.commit()
    conn.close()


def _make_dangling_fk_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    # FK enforcement OFF so we can plant a dangling edge (the mission-control class).
    conn.executescript(
        """
        PRAGMA foreign_keys=OFF;
        CREATE TABLE tracks (track_id TEXT PRIMARY KEY);
        CREATE TABLE deps (
            id INTEGER PRIMARY KEY,
            from_track TEXT REFERENCES tracks(track_id)
        );
        INSERT INTO tracks VALUES ('t1');
        INSERT INTO deps (from_track) VALUES ('ghost-track');
        """
    )
    conn.commit()
    conn.close()


class TestCheckStoreIntegrity:
    def test_clean_db_is_ok(self, tmp_path):
        db = tmp_path / "runtime_coordination.db"
        _make_clean_db(db)
        report = check_store_integrity(db)
        assert report.ok
        assert report.fk_violations == []
        assert report.integrity_errors == []

    def test_dangling_fk_detected(self, tmp_path):
        db = tmp_path / "runtime_coordination.db"
        _make_dangling_fk_db(db)
        report = check_store_integrity(db)
        assert not report.ok
        assert len(report.fk_violations) == 1
        assert any("deps" in str(v[0]) for v in report.fk_violations)

    def test_missing_db_reports_ok(self, tmp_path):
        report = check_store_integrity(tmp_path / "nope.db")
        assert report.ok


class TestPreflightAdvisoryVsStrict:
    def test_advisory_does_not_raise_on_violation(self, tmp_path, capsys):
        db = tmp_path / "runtime_coordination.db"
        _make_dangling_fk_db(db)
        report = preflight_or_report(db, label="mission-control")
        assert not report.ok
        err = capsys.readouterr().err
        assert "dangling FK" in err
        assert "advisory only" in err

    def test_env_profile_enforced_raises_on_violation(self, tmp_path, monkeypatch):
        monkeypatch.setenv(KEY, "enforced")
        db = tmp_path / "runtime_coordination.db"
        _make_dangling_fk_db(db)
        with pytest.raises(StoreIntegrityError, match="VNX_ENFORCEMENT_PROFILE=enforced"):
            preflight_or_report(db, label="mission-control")

    def test_clean_db_silent_and_no_raise_even_when_enforced(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setenv(KEY, "enforced")
        db = tmp_path / "runtime_coordination.db"
        _make_clean_db(db)
        report = preflight_or_report(db)
        assert report.ok
        assert capsys.readouterr().err == ""


def _row_store(tmp_path: Path, value: str) -> Path:
    """A readable store with FK violations and a project row for the profile."""
    db = tmp_path / "state" / "runtime_coordination.db"
    db.parent.mkdir(parents=True)
    _make_dangling_fk_db(db)
    conn = sqlite3.connect(db)
    config_store_db.set_config(conn, PID, KEY, value, actor="op", approval_id="test-approval")
    conn.close()
    return db


def _row_warnings(caplog):
    return [r.getMessage() for r in caplog.records
            if r.name == "store_integrity" and r.levelno == logging.WARNING]


def test_project_row_enforced_warns_once_and_does_not_abort(tmp_path, caplog, capsys):
    db = _row_store(tmp_path, "enforced")
    with caplog.at_level(logging.WARNING):
        preflight_or_report(db, label=PID, project_id=PID)
        preflight_or_report(db, label=PID, project_id=PID)
    warnings = _row_warnings(caplog)
    assert len(warnings) == 1, warnings
    for part in (PID, KEY, "'enforced'", "does not apply", "'shadow' from default"):
        assert part in warnings[0]
    assert "advisory only" in capsys.readouterr().err


def test_unreadable_store_and_no_strict_storeless_layer_is_advice(tmp_path, monkeypatch, caplog, capsys):
    db = _row_store(tmp_path, "enforced")

    def _locked(*_a, **_k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(config_store_db, "read_config", _locked)
    with caplog.at_level(logging.WARNING):
        report = preflight_or_report(db, label=PID, project_id=PID)
    assert not report.ok
    assert "advisory only" in capsys.readouterr().err
    assert _row_warnings(caplog) == []


@pytest.mark.parametrize("env, override, expected", [
    (None, None, False), ("shadow", None, False), ("enforced", None, True),
    ("enforced", "shadow", False), (None, "enforced", True), ("bogus", None, True),
])
def test_strict_fk_follows_the_storeless_profile(monkeypatch, env, override, expected):
    if env is not None:
        monkeypatch.setenv(KEY, env)
    if override is not None:
        monkeypatch.setenv("VNX_OVERRIDE_ENFORCEMENT_PROFILE", override)
    assert strict_fk_enabled() is expected


def test_old_env_name_has_no_effect(tmp_path, monkeypatch):
    monkeypatch.setenv("VNX_MIGRATE_" + "STRICT_FK", "1")
    db = tmp_path / "runtime_coordination.db"
    _make_dangling_fk_db(db)
    assert not preflight_or_report(db).ok


def test_storeless_read_does_not_load_config_runtime(tmp_path):
    db = _row_store(tmp_path, "enforced")
    code = ("import sys; sys.path.insert(0, %r); import store_integrity as s; "
            "s.strict_fk_enabled(%r, %r); print('config_runtime' in sys.modules)"
            % (_LIB, str(db.parent), PID))
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    assert out.strip() == "False", out


def _migrate(tmp_path, monkeypatch, runs):
    """Run vnx migrate's pipeline on a violating store; migrate_future_system.run is recorded."""
    from vnx_cli.commands import migrate as migrate_mod
    monkeypatch.setitem(sys.modules, "migrate_future_system",
                        types.SimpleNamespace(run=lambda **kw: runs.append(kw)))
    data_root = tmp_path
    migrate_mod._run_future_system_pipeline(data_root, PID, backup=False)
    return data_root


def test_migration_env_enforced_aborts_before_its_first_change(tmp_path, monkeypatch):
    _row_store(tmp_path, "shadow")  # the stored shadow is not applied either
    monkeypatch.setenv(KEY, "enforced")
    runs = []
    with pytest.raises(StoreIntegrityError):
        _migrate(tmp_path, monkeypatch, runs)
    assert runs == []
    assert not (tmp_path / ".vnx-project-id").exists()


def test_migration_project_row_enforced_warns_and_migrates(tmp_path, monkeypatch, caplog):
    _row_store(tmp_path, "enforced")
    runs = []
    with caplog.at_level(logging.WARNING):
        data_root = _migrate(tmp_path, monkeypatch, runs)
    assert len(runs) == 1 and runs[0]["data_dir"] == data_root
    assert len(_row_warnings(caplog)) == 1
