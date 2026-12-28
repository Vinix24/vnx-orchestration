"""ADR-100, part 4: VNX_CODEX_BUILDER lets codex build; off by default, and every doubt is off."""
import sqlite3
import sys
from dataclasses import replace

import pytest

import config_registry
import config_store_db
import test_golf_schoon_r29_characterisation as r29
from dispatch_plan import ExecutionPlan, Reject, compile_plan
from dispatch_spec import Provider
from test_dispatch_plan import _healthy_snapshot, _make_vspec

SWITCH = "VNX_CODEX_BUILDER"
REFUSED = [Provider.KIMI, Provider.DEEPSEEK_HARNESS, Provider.GLM_HARNESS]


@pytest.fixture(autouse=True)
def _no_env(monkeypatch):
    for name in (SWITCH, "VNX_OVERRIDE_CODEX_BUILDER"):
        monkeypatch.delenv(name, raising=False)


def _store(tmp_path, value, project="vnx-dev"):
    state = tmp_path / "vnx-data/state"
    state.mkdir(parents=True)
    with sqlite3.connect(state / "runtime_coordination.db") as conn:
        config_store_db.set_config(conn, project, SWITCH, "1", actor="test", approval_id="a-1")
        conn.execute("UPDATE project_config SET config_value = ?", (value,))


def _door(tmp_path, monkeypatch, provider="codex"):
    """What the door measures for ``provider``, and what compile_plan makes of it."""
    snap, _ = r29._snapshot(tmp_path, monkeypatch, provider=provider)
    on = snap.codex_builder_enabled
    return on, compile_plan(_make_vspec(provider=Provider(provider), tmp_path=tmp_path),
                            replace(_healthy_snapshot(), codex_builder_enabled=on))


def _assert_refused(on, result):
    assert on is False and isinstance(result, Reject) and result.code == "lane_unsandboxed"
    assert f"vnx config set {SWITCH} 1" in result.reason and "--approval-id" in result.reason
    assert "no builder sandbox" not in result.reason


@pytest.mark.parametrize("value, noisy", [(None, False), ("0", False), ("maybe", True), ("", True)])
def test_off_unset_or_no_switch_refuses_and_names_the_key(tmp_path, monkeypatch, capsys, value, noisy):
    if value is not None:
        _store(tmp_path, value)
    _assert_refused(*_door(tmp_path, monkeypatch))
    err = capsys.readouterr().err
    assert (SWITCH in err) is noisy and "maybe" not in err


@pytest.mark.parametrize("how", ["store", "raises"])
def test_an_unreadable_key_refuses_and_says_so(tmp_path, monkeypatch, capsys, how):
    if how == "store":
        (tmp_path / "vnx-data/state").mkdir(parents=True)
        (tmp_path / "vnx-data/state/runtime_coordination.db").write_text("no database, invented")
    else:
        monkeypatch.setattr(config_store_db, "make_db_resolver", _boom)
    _assert_refused(*_door(tmp_path, monkeypatch))
    assert SWITCH in (err := capsys.readouterr().err) and "invented" not in err


def _boom(*_a, **_k):
    raise RuntimeError("invented")


def test_on_gives_a_plan_on_the_provider_lane(tmp_path, monkeypatch, capsys):
    _store(tmp_path, "1")
    on, plan = _door(tmp_path, monkeypatch)
    assert on is True and isinstance(plan, ExecutionPlan)
    assert (plan.lane, plan.provider) == ("provider", Provider.CODEX) and SWITCH not in capsys.readouterr().err


def test_the_row_of_another_project_opens_nothing(tmp_path, monkeypatch):
    _store(tmp_path, "1", project="vnx-dev-2")
    _assert_refused(*_door(tmp_path, monkeypatch))


@pytest.mark.parametrize("name", [SWITCH, "VNX_OVERRIDE_CODEX_BUILDER"])
def test_the_environment_opens_nothing(tmp_path, monkeypatch, name):
    monkeypatch.setenv(name, "1")  # no approval stands behind it: any process can set it
    _assert_refused(*_door(tmp_path, monkeypatch))
    result = compile_plan(_make_vspec(provider=Provider.CODEX, tmp_path=tmp_path), _healthy_snapshot())
    _assert_refused(False, result)


@pytest.mark.parametrize("provider", REFUSED)
def test_kimi_and_the_harness_lanes_stay_refused_with_the_key_on(tmp_path, provider):
    snapshot = replace(_healthy_snapshot(), codex_builder_enabled=True)
    result = compile_plan(_make_vspec(provider=provider, tmp_path=tmp_path), snapshot)
    assert isinstance(result, Reject) and result.code == "lane_unsandboxed" and SWITCH not in result.reason


def test_a_claude_dispatch_never_reads_the_key(tmp_path, monkeypatch):
    real = config_registry.resolve_with_source

    def read(key, *args, **kwargs):
        assert key != SWITCH
        return real(key, *args, **kwargs)

    monkeypatch.setattr(config_registry, "resolve_with_source", read)
    on, plan = _door(tmp_path, monkeypatch, provider="claude")
    assert on is False and plan.lane == "claude_headless"
    monkeypatch.setattr(config_store_db, "make_db_resolver", _boom)
    assert sys.modules["dispatch_cli"]._codex_builder_enabled(
        _make_vspec(tmp_path=tmp_path).spec, tmp_path) is False


def test_the_key_is_off_and_needs_an_approval():
    entry = config_registry.CONFIG_REGISTRY[SWITCH]
    assert (entry.type, entry.default, entry.scope, entry.requires_approval) == ("bool", "0", "project", True)
