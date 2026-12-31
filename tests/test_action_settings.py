"""ADR-118 AB-K: the settings of the approval box. Every folder and project is invented."""
import json
import sqlite3
from pathlib import Path

import pytest

import action_settings
import config_registry
import config_store_db

PID, SWITCH, FOLDER = "vnx-dev", "VNX_BUSINESS", "VNX_ACTION_CONTENT_DIR"
NUMBERS = {"VNX_ACTION_EXPIRY_H": ("expiry_h", 72), "VNX_ACTION_APPROVAL_TTL_H": ("approval_ttl_h", 24),
           "VNX_ACTION_UNCLAIMED_H": ("unclaimed_h", 24), "VNX_ACTION_CLAIM_LEASE_S": ("claim_lease_s", 900),
           "VNX_ACTION_PROBE_MAX_AGE_H": ("probe_max_age_h", 36), "VNX_ACTION_REVISION_ROUNDS": ("revision_rounds", 2),
           "VNX_ACTION_REVISION_DUE_H": ("revision_due_h", 24)}
DEFAULTS = action_settings.Settings("off", 72, 24, 24, 900, 36, 2, 24, None)


@pytest.fixture(autouse=True)
def _hermetic(tmp_path, monkeypatch):
    monkeypatch.setenv("VNX_GLOBAL_CONFIG_FILE", str(tmp_path / "global.json"))
    for key in (SWITCH, FOLDER, *NUMBERS):
        monkeypatch.delenv(key, raising=False)
        monkeypatch.delenv("VNX_OVERRIDE_" + key[4:], raising=False)


def row(state: Path, values, project=PID):
    """Write rows past the validation of the store, as a damaged or hand-edited store would hold them."""
    with sqlite3.connect(state / "runtime_coordination.db") as conn:
        config_store_db.ensure_config_tables(conn)
        conn.executemany("INSERT OR REPLACE INTO project_config (project_id, config_key, config_value, updated_by) "
                         "VALUES (?, ?, ?, 'op')", [(project, key, value) for key, value in values.items()])


def test_without_a_row_every_value_is_the_default(tmp_path):
    row(tmp_path, {})
    assert action_settings.read(PID, tmp_path) == DEFAULTS


def test_the_keys_need_approval_and_the_switch_names_its_four_values():
    rows = [config_registry.CONFIG_REGISTRY[key] for key in (SWITCH, FOLDER, *NUMBERS)]
    assert all((one.category, one.requires_approval, one.scope) == ("gate", True, "project") for one in rows)
    assert rows[0].allowed_values == ("off", "shadow", "trial", "on")
    assert all(config_registry.CONFIG_REGISTRY[key].minimum == 1 for key in NUMBERS)


@pytest.mark.parametrize("mode", ["off", "shadow", "trial", "on"])
def test_the_row_of_this_project_counts_and_no_other(tmp_path, mode):
    values = {SWITCH: mode, FOLDER: " box/content ", **{key: "7" for key in NUMBERS}}
    row(tmp_path, values)
    assert action_settings.read(PID, tmp_path) == action_settings.Settings(mode, 7, 7, 7, 7, 7, 7, 7, " box/content ")
    for other in ("other-dev", "", None):
        assert action_settings.read(other, tmp_path) == DEFAULTS


def test_no_environment_and_no_global_file_changes_anything(tmp_path, monkeypatch):
    values = {SWITCH: "on", FOLDER: "elsewhere", **{key: "7" for key in NUMBERS}}
    (tmp_path / "global.json").write_text(json.dumps(
        {"version": 1, "values": {key: {"value": value} for key, value in values.items()}}))
    for key, value in values.items():
        monkeypatch.setenv(key, value)
        monkeypatch.setenv("VNX_OVERRIDE_" + key[4:], value)
    assert config_registry.resolve_with_source(SWITCH)[0] == "on"
    row(tmp_path, {})
    assert action_settings.read(PID, tmp_path) == DEFAULTS


@pytest.mark.parametrize("value", ["ON", "On", " on", "on ", "1", "true", "live", "", b"on"])
def test_a_wrong_switch_value_is_off(tmp_path, value):
    row(tmp_path, {SWITCH: value})
    assert action_settings.read(PID, tmp_path).mode == "off"


@pytest.mark.parametrize("value", ["0", "-3", "+3", "true", "1.5", " 5", "5 ", "5\n", "", "many", "9" * 30, "9" * 9000, b"5"],
                         ids=lambda value: repr(value[:8]))
def test_a_wrong_number_gives_the_default(tmp_path, value):
    row(tmp_path, {key: value for key in NUMBERS})
    assert action_settings.read(PID, tmp_path) == DEFAULTS


def test_more_than_ten_years_of_hours_gives_the_default_and_seconds_stay(tmp_path):
    for value, hours, seconds in (("9" * 9, (72, 24, 24, 36, 24), 999_999_999), ("87601", (72, 24, 24, 36, 24), 87_601),
                                  ("87600", (87_600,) * 5, 87_600)):
        row(tmp_path, {key: value for key in NUMBERS})
        got = action_settings.read(PID, tmp_path)
        assert (got.expiry_h, got.approval_ttl_h, got.unclaimed_h, got.probe_max_age_h, got.revision_due_h) == hours
        assert got.claim_lease_s == seconds


@pytest.mark.parametrize("value", ["", b"box"])
def test_an_empty_or_unreadable_folder_is_none(tmp_path, value):
    row(tmp_path, {FOLDER: value})
    assert action_settings.read(PID, tmp_path).content_dir is None


def test_a_damaged_store_and_a_missing_folder_give_the_defaults(tmp_path):
    row(tmp_path, {SWITCH: "on"})
    (tmp_path / "runtime_coordination.db").write_bytes(b"no database" * 99)
    assert action_settings.read(PID, tmp_path) == DEFAULTS
    assert action_settings.read(PID, tmp_path / "absent") == DEFAULTS
