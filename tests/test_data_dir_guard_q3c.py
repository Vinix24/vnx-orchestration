"""Data-dir guard in two phases: record during path resolution, enforce after autowire (PR-Q3c-1/2, V6.2)."""
import sqlite3
import subprocess
import sys
import warnings
from pathlib import Path
from unittest import mock

import pytest

LIB = Path(__file__).resolve().parent.parent / "scripts" / "lib"
sys.path.insert(0, str(LIB))

import config_registry as cr
import config_runtime as crt
import config_store_db as cs
import data_dir_guard
import vnx_paths

PID = "q3cproj"
KEY = "VNX_ENFORCEMENT_PROFILE"


@pytest.fixture(autouse=True)
def _clean(tmp_path, monkeypatch):
    for k in (KEY, "VNX_OVERRIDE_ENFORCEMENT_PROFILE", "VNX_STATE_DIR", "VNX_PROJECT_ID"):
        monkeypatch.delenv(k, raising=False)
    home = tmp_path / "home"
    (home / ".vnx-data" / PID).mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(vnx_paths, "resolve_paths", lambda: {})
    monkeypatch.setattr(crt, "_wire_status", None)
    crt._wired_for.clear()
    cr.set_db_resolver(None)
    cr.set_default_project_id(None)
    yield
    crt._wired_for.clear()
    cr.set_db_resolver(None)
    cr.set_default_project_id(None)


def _phase1(tmp_path):
    """Run phase 1 on a data dir outside the project's central dir; returns the mismatch warnings."""
    wrong = tmp_path / "wrong-data"
    wrong.mkdir(exist_ok=True)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        data_dir_guard.check_data_dir_project_id_guard(wrong, PID)
    return [w for w in caught if issubclass(w.category, data_dir_guard.VNXDataDirMismatchWarning)]


def _store(tmp_path, value):
    sd = tmp_path / "state"
    sd.mkdir()
    conn = sqlite3.connect(sd / "runtime_coordination.db")
    cs.set_config(conn, PID, KEY, value, actor="op", approval_id="test-approval")
    conn.close()
    return sd


def test_phase1_records_path_expected_dir_and_project(tmp_path):
    assert len(_phase1(tmp_path)) == 1
    found = data_dir_guard.recorded()
    assert found.data_dir == (tmp_path / "wrong-data").resolve()
    assert found.expected == (Path.home() / ".vnx-data" / PID).resolve()
    assert found.project_id == PID
    data_dir_guard.clear_recorded()
    assert data_dir_guard.recorded() is None


def test_a_env_enforced_row_shadow_follows_the_row(tmp_path, monkeypatch):
    monkeypatch.setenv(KEY, "enforced")
    assert len(_phase1(tmp_path)) == 1  # phase 1 warns and does not abort
    assert data_dir_guard.recorded().project_id == PID
    sd = _store(tmp_path, "shadow")
    assert crt.autowire(state_dir=sd, project_id=PID) is True  # the row says shadow: no abort


def test_b_env_enforced_without_store_aborts(tmp_path, monkeypatch):
    monkeypatch.setenv(KEY, "enforced")
    _phase1(tmp_path)
    empty = tmp_path / "no-store"
    empty.mkdir()
    with pytest.raises(RuntimeError, match="VNX data-dir mismatch"):
        crt.autowire(state_dir=empty, project_id=PID)
    assert crt.wire_status().cause == "store_missing"


def test_c_override_enforced_beats_row_shadow(tmp_path, monkeypatch):
    monkeypatch.setenv("VNX_OVERRIDE_ENFORCEMENT_PROFILE", "enforced")
    _phase1(tmp_path)
    sd = _store(tmp_path, "shadow")
    with pytest.raises(RuntimeError, match="VNX data-dir mismatch"):
        crt.autowire(state_dir=sd, project_id=PID)


def test_row_enforced_aborts_after_the_store_is_read(tmp_path):
    _phase1(tmp_path)
    sd = _store(tmp_path, "enforced")
    with pytest.raises(RuntimeError, match="VNX data-dir mismatch"):
        crt.autowire(state_dir=sd, project_id=PID)


def test_default_profile_warns_and_continues(tmp_path):
    assert len(_phase1(tmp_path)) == 1
    empty = tmp_path / "no-store"
    empty.mkdir()
    assert crt.autowire(state_dir=empty, project_id=PID) is False
    assert data_dir_guard.recorded() is not None


def test_profile_enforced_phase1_never_raises_autowire_aborts(tmp_path, monkeypatch):
    """PR-Q3c-2: no VNX_DATA_DIR_GUARD anywhere; the profile alone decides, and only in phase 2."""
    monkeypatch.setenv(KEY, "enforced")
    caught = _phase1(tmp_path)
    assert len(caught) == 1
    assert data_dir_guard.recorded().project_id == PID
    empty = tmp_path / "no-store"
    empty.mkdir()
    with pytest.raises(RuntimeError, match="VNX_ENFORCEMENT_PROFILE=enforced aborts"):
        crt.autowire(state_dir=empty, project_id=PID)


@pytest.mark.parametrize("old", ["enforce", "off"])
def test_old_guard_variable_is_ignored(tmp_path, monkeypatch, old):
    """VNX_DATA_DIR_GUARD is gone: ``enforce`` no longer aborts and ``off`` no longer silences."""
    monkeypatch.setenv("VNX_DATA_DIR_GUARD", old)
    assert len(_phase1(tmp_path)) == 1
    assert data_dir_guard.recorded().project_id == PID
    empty = tmp_path / "no-store"
    empty.mkdir()
    assert crt.autowire(state_dir=empty, project_id=PID) is False


@pytest.mark.parametrize("profile", [None, "enforced"])
def test_phase1_reads_no_configuration(tmp_path, monkeypatch, profile):
    """ADR-087 decision 5: phase 1 never calls into enforcement_profile or config_registry."""
    import enforcement_profile

    if profile:
        monkeypatch.setenv(KEY, profile)

    def _boom(*_a, **_k):
        raise AssertionError("phase 1 read configuration")

    for name in ("enforced_storeless", "read"):
        monkeypatch.setattr(enforcement_profile, name, _boom)
    for name in ("resolve_with_source", "get"):
        monkeypatch.setattr(cr, name, _boom)
    caught = _phase1(tmp_path)
    assert len(caught) == 1
    assert "VNX_ENFORCEMENT_PROFILE=enforced aborts" in str(caught[0].message)
    found = data_dir_guard.recorded()
    assert found.project_id == PID and str(caught[0].message) == found.message


def test_no_finding_enforced_is_a_noop(tmp_path, monkeypatch):
    monkeypatch.setenv(KEY, "enforced")
    data_dir_guard.check_data_dir_project_id_guard(Path.home() / ".vnx-data" / PID, PID)
    assert data_dir_guard.recorded() is None
    data_dir_guard.enforce_recorded(True)


def test_enforce_recorded_follows_its_argument(tmp_path):
    _phase1(tmp_path)
    data_dir_guard.enforce_recorded(False)
    with pytest.raises(RuntimeError, match="VNX data-dir mismatch"):
        data_dir_guard.enforce_recorded(True)


def test_unreadable_store_reads_as_enforced(tmp_path):
    _phase1(tmp_path)
    sd = _store(tmp_path, "shadow")
    (sd / "runtime_coordination.db").write_bytes(b"not a sqlite database")
    with pytest.raises(RuntimeError, match="VNX data-dir mismatch"):
        crt.autowire(state_dir=sd, project_id=PID)


def test_autowire_reaches_phase2_once_without_recursion(tmp_path, monkeypatch):
    _phase1(tmp_path)
    sd = _store(tmp_path, "shadow")
    spy = mock.Mock(wraps=data_dir_guard.enforce_recorded)
    monkeypatch.setattr(data_dir_guard, "enforce_recorded", spy)
    assert crt.autowire(state_dir=sd, project_id=PID) is True
    spy.assert_called_once_with(False)


def test_importing_the_guard_leaves_config_runtime_unloaded():
    code = ("import sys; sys.path.insert(0, %r); import data_dir_guard; "
            "assert 'config_runtime' not in sys.modules, sorted(sys.modules)" % str(LIB))
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def test_stderr_filter_drops_only_the_one_mismatch_warning():
    from conftest import drop_data_dir_mismatch_warning as drop
    warning = "/x/vnx_paths.py:674: VNXDataDirMismatchWarning: VNX data-dir mismatch: resolved data-dir /t\n"
    other = '{"code":"a"}\n'
    assert drop(other + warning + "  guard(source)\n" + other) == other + other
    assert drop(warning + "not indented\n") == "not indented\n"
    assert drop("x: UserWarning: VNX data-dir mismatch: y\n  src\n") == "x: UserWarning: VNX data-dir mismatch: y\n  src\n"
    assert drop(warning + warning) == warning
