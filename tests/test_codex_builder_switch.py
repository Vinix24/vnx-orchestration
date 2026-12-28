"""ADR-100, part 4: VNX_CODEX_BUILDER lets codex build; off by default, and every doubt is off."""
import sqlite3
from dataclasses import replace

import pytest

import config_registry
import config_store_db
import test_golf_schoon_r29_characterisation as r29
from dispatch_plan import ExecutionPlan, Reject, compile_plan
from dispatch_spec import Provider
from test_dispatch_plan import _healthy_snapshot, _make_vspec

SWITCH = "VNX_CODEX_BUILDER"


@pytest.fixture(autouse=True)
def _no_env(monkeypatch):
    for name in (SWITCH, "VNX_OVERRIDE_CODEX_BUILDER"):
        monkeypatch.delenv(name, raising=False)


def _store(tmp_path, value, project="vnx-dev", approval="a-1"):
    (state := tmp_path / "vnx-data/state").mkdir(parents=True)
    with sqlite3.connect(state / "runtime_coordination.db") as conn:
        config_store_db.set_config(conn, project, SWITCH, "1", actor="test", approval_id="a-1")
        if (value, approval) != ("1", "a-1"):  # the writer refuses these
            conn.execute("UPDATE project_config SET config_value = ?, approval_id = ?", (value, approval))


def _door(tmp_path, monkeypatch, provider="codex"):
    on = r29._snapshot(tmp_path, monkeypatch, provider=provider)[0].codex_builder_enabled
    return on, compile_plan(_make_vspec(provider=Provider(provider), tmp_path=tmp_path),
                            replace(_healthy_snapshot(), codex_builder_enabled=on))


def _assert_refused(on, result):
    assert on is False and isinstance(result, Reject) and result.code == "lane_unsandboxed"
    assert f"vnx config set {SWITCH} 1" in result.reason and "--approval-id" in result.reason and "no builder sandbox" not in result.reason


@pytest.mark.parametrize("stored, reason", [
    ({}, None), ({"value": "0"}, None), ({"value": "1", "project": "vnx-dev-2"}, None),
    ({"value": "maybe"}, "no switch"), ({"value": ""}, "no switch"), ({"value": " 1"}, "no switch"),
    *[({"value": "1", "approval": blank}, "ApprovalMissing") for blank in ("", " ", None)],
    ({"value": "1"}, "DatabaseError"), ({"value": "1"}, "RuntimeError")])
def test_every_other_state_refuses_and_a_doubt_says_why(tmp_path, monkeypatch, capsys, stored, reason):
    if stored:
        _store(tmp_path, **stored)
    if reason == "DatabaseError":
        (tmp_path / "vnx-data/state/runtime_coordination.db").write_text("no database, invented")
    if reason == "RuntimeError":
        monkeypatch.setattr(config_store_db, "read_approved", _boom)
    _assert_refused(*_door(tmp_path, monkeypatch))
    err = capsys.readouterr().err
    assert (f"({reason})" in err) is (SWITCH in err) is bool(reason) and "maybe" not in err and "invented" not in err


def _boom(*_a, **_k):
    raise RuntimeError("invented")


def test_on_gives_a_plan_on_the_provider_lane(tmp_path, monkeypatch, capsys):
    _store(tmp_path, "1")
    on, plan = _door(tmp_path, monkeypatch)
    assert on is True and isinstance(plan, ExecutionPlan)
    assert (plan.lane, plan.provider) == ("provider", Provider.CODEX) and SWITCH not in capsys.readouterr().err


@pytest.mark.parametrize("name", [SWITCH, "VNX_OVERRIDE_CODEX_BUILDER", "VNX_GLOBAL_CONFIG_FILE"])
def test_the_environment_opens_nothing(tmp_path, monkeypatch, name):
    (own := tmp_path / "own.json").write_text('{"version": 1, "values": {"%s": {"value": "1", "approval_id": "a-1"}}}' % SWITCH)
    monkeypatch.setenv(name, str(own) if name == "VNX_GLOBAL_CONFIG_FILE" else "1")  # any process can set it
    _assert_refused(*_door(tmp_path, monkeypatch))
    _assert_refused(False, compile_plan(_make_vspec(provider=Provider.CODEX, tmp_path=tmp_path), _healthy_snapshot()))


@pytest.mark.parametrize("provider", [Provider.KIMI, Provider.DEEPSEEK_HARNESS, Provider.GLM_HARNESS])
def test_kimi_and_the_harness_lanes_stay_refused_with_the_key_on(tmp_path, provider):
    snapshot = replace(_healthy_snapshot(), codex_builder_enabled=True)
    result = compile_plan(_make_vspec(provider=provider, tmp_path=tmp_path), snapshot)
    assert isinstance(result, Reject) and result.code == "lane_unsandboxed" and SWITCH not in result.reason


def test_a_claude_dispatch_never_reads_the_key(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(config_store_db, "read_approved", _boom)  # a read would leave the line on stderr
    on, plan = _door(tmp_path, monkeypatch, provider="claude")
    assert on is False and plan.lane == "claude_headless" and SWITCH not in capsys.readouterr().err


def test_the_key_is_off_and_needs_an_approval():
    assert ((entry := config_registry.CONFIG_REGISTRY[SWITCH]).type, entry.default, entry.scope, entry.requires_approval) == ("bool", "0", "project", True)
