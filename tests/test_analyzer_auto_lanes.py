"""config-een-oppervlak PR-4b: the analyzer default is ``auto``, Ollama gets one preflight per run,
and a session with no eligible lane is deferred (``no_eligible_lane``), not failed.

Claude is patched as an external process (``subprocess.run``); Ollama is a host on a closed port or a
patched ``/api/tags`` answer. Nothing starts a real provider.
"""

import json
import sqlite3
import subprocess
from unittest.mock import MagicMock, patch

import pytest

from test_analyzer_inhoudsgrens import (  # noqa: F401  (world is the shared fixture)
    DeepAnalyzer, LLMOutcome, _by_session, _ok, _run, _suggestion_text, _write_session,
    da_module, fail_closed_exit_code, world,
)
import config_registry
import provider_switch

CLOSED_PORT_HOST = "http://127.0.0.1:1"


@pytest.fixture
def auto_world(world, monkeypatch):
    """``world`` with the strategy under test, a cold Ollama preflight cache and no ledger writes."""
    monkeypatch.setattr(da_module, "llm_strategy", lambda: "auto")
    monkeypatch.setattr(DeepAnalyzer, "_ollama_probed", None)
    monkeypatch.setattr(DeepAnalyzer, "_ollama_reason", "")
    monkeypatch.setenv("VNX_OLLAMA_HOST", CLOSED_PORT_HOST)
    monkeypatch.setattr(da_module, "resolve_claude_cli", lambda: "claude")
    monkeypatch.setattr(da_module, "_book_analysis_call", MagicMock())
    for n in range(3):
        _write_session(world["projects"], f"-fabric{n}", f"s-open-{n}", cwd=world["fabric"])
    return world


def _claude_ok():
    return MagicMock(return_value=subprocess.CompletedProcess(
        ["claude"], 0, stdout=_suggestion_text(), stderr=""))


def _claude_broken():
    return MagicMock(return_value=subprocess.CompletedProcess(
        ["claude"], 1, stdout="", stderr="not logged in"))


def _warnings():
    seen = []
    patcher = patch.object(da_module, "log", side_effect=lambda level, msg: seen.append((level, msg)))
    return seen, patcher


def test_registry_default_is_auto_and_allowed_values_stay():
    entry = config_registry.CONFIG_REGISTRY["VNX_ANALYZER_LLM"]
    assert entry.default == "auto"
    assert set(entry.allowed_values) == {"auto", "ollama-only", "claude-only", "deepseek-harness"}


def test_a_no_ollama_within_the_brake_every_session_goes_via_claude(auto_world):
    run = _claude_ok()
    with patch.object(da_module.subprocess, "run", run):
        stats = _run(auto_world)
    assert run.call_count == 3
    assert (stats.deep_attempts, stats.deep_failures, stats.sessions_deep) == (3, 0, 3)
    assert stats.deep_no_lane_deferred == 0
    assert fail_closed_exit_code(stats) == 0
    assert all(r["deep_analysis_json"] for r in _by_session(auto_world["db"]).values())


def test_b_no_ollama_over_the_brake_defers_everything_with_one_warning(auto_world, monkeypatch):
    monkeypatch.setattr(da_module, "AUTO_CLAUSE_MAX_SESSIONS", 2)
    run = _claude_ok()
    seen, log_patch = _warnings()
    with patch.object(da_module.subprocess, "run", run), log_patch:
        stats = _run(auto_world)
    run.assert_not_called()
    assert (stats.deep_attempts, stats.deep_failures, stats.deep_no_lane_deferred) == (0, 0, 3)
    assert fail_closed_exit_code(stats) == 0
    warned = [m for lvl, m in seen if lvl == "WARNING" and "No eligible lane" in m]
    assert len(warned) == 1
    assert "claude-max:" in warned[0] and "cost brake" in warned[0] and "ollama:" in warned[0]
    rows = _by_session(auto_world["db"])
    assert {r["deep_deferred_reason"] for r in rows.values()} == {"no_eligible_lane"}
    assert all(r["deep_analysis_json"] is None for r in rows.values())


def test_c_ollama_only_without_ollama_defers_with_one_preflight(auto_world, monkeypatch):
    monkeypatch.setattr(da_module, "llm_strategy", lambda: "ollama-only")
    run = _claude_ok()
    seen, log_patch = _warnings()
    with patch.object(da_module.subprocess, "run", run), log_patch, \
            patch.object(DeepAnalyzer, "_fetch_ollama_tags",
                         wraps=DeepAnalyzer._fetch_ollama_tags) as fetch:
        stats = _run(auto_world)
    assert fetch.call_count == 1
    run.assert_not_called()
    assert (stats.deep_attempts, stats.deep_failures, stats.deep_no_lane_deferred) == (0, 0, 3)
    assert fail_closed_exit_code(stats) == 0
    warned = [m for lvl, m in seen if lvl == "WARNING" and "No eligible lane" in m]
    assert len(warned) == 1 and "ollama:" in warned[0] and "claude-max" not in warned[0]


def test_deferred_open_sessions_are_analysed_on_the_next_run(auto_world, monkeypatch):
    monkeypatch.setattr(da_module, "AUTO_CLAUSE_MAX_SESSIONS", 2)
    with patch.object(da_module.subprocess, "run", _claude_ok()):
        _run(auto_world)
    monkeypatch.setattr(da_module, "AUTO_CLAUSE_MAX_SESSIONS", 50)
    with patch.object(da_module.subprocess, "run", _claude_ok()) as run:
        stats = _run(auto_world)
    assert run.call_count == 3 and stats.deep_failures == 0
    assert all(r["deep_analysis_json"] for r in _by_session(auto_world["db"]).values())


def test_claude_proved_unavailable_is_not_called_again_this_run(auto_world):
    run = _claude_broken()
    with patch.object(da_module.subprocess, "run", run):
        stats = _run(auto_world)
    assert run.call_count == 1, "one failed call proves claude unavailable for the run"
    assert stats.deep_attempts == 1 and stats.deep_failures == 1
    assert stats.deep_no_lane_deferred == 2


def test_a_reachable_ollama_takes_the_sessions_claude_may_not(auto_world, monkeypatch):
    monkeypatch.setattr(da_module, "AUTO_CLAUSE_MAX_SESSIONS", 2)
    tags = {"models": [{"name": da_module.ollama_model()}]}
    ollama = MagicMock(return_value=_ok())
    run = _claude_ok()
    with patch.object(da_module.subprocess, "run", run), \
            patch.object(DeepAnalyzer, "_fetch_ollama_tags", return_value=tags) as fetch, \
            patch.object(DeepAnalyzer, "_try_ollama", ollama):
        stats = _run(auto_world)
    run.assert_not_called()
    assert fetch.call_count == 1 and ollama.call_count == 3
    assert (stats.deep_attempts, stats.deep_failures, stats.deep_no_lane_deferred) == (3, 0, 0)


def test_a_switched_off_local_family_makes_no_preflight(auto_world, monkeypatch):
    monkeypatch.setattr(da_module, "llm_strategy", lambda: "ollama-only")
    denied = provider_switch.SwitchDecision(
        identifier="ollama", allowed=False, family="local", source="file", scope="global",
        consumer="deep_analyzer.ollama")
    with patch.object(provider_switch, "decide", return_value=denied), \
            patch.object(DeepAnalyzer, "_fetch_ollama_tags") as fetch:
        stats = _run(auto_world)
    fetch.assert_not_called()
    assert stats.deep_disabled_skips == 3 and stats.deep_no_lane_deferred == 0


@pytest.mark.parametrize("body,needle", [
    ({"models": []}, "zero models"),
    ({"models": "x"}, "zero models"),
    ({}, "zero models"),
    ({"models": [{"name": "other:1b"}]}, "not found"),
])
def test_preflight_verdict_names_why_ollama_is_unusable(monkeypatch, body, needle):
    with patch.object(DeepAnalyzer, "_fetch_ollama_tags", return_value=body):
        assert needle in DeepAnalyzer._ollama_verdict()


def test_preflight_verdict_for_an_unreadable_answer_stays_a_refusal():
    with patch.object(DeepAnalyzer, "_fetch_ollama_tags", side_effect=ValueError("bad json")):
        assert "not reachable" in DeepAnalyzer._ollama_verdict()


def test_claude_only_and_deepseek_never_defer_for_no_lane(auto_world, monkeypatch):
    monkeypatch.setattr(da_module, "llm_strategy", lambda: "claude-only")
    with patch.object(da_module.subprocess, "run", _claude_broken()):
        stats = _run(auto_world)
    assert stats.deep_no_lane_deferred == 0 and stats.deep_failures == 3


def _defer_all(world, monkeypatch):
    """First run with the cost brake at 0: every open session is stored as a no-lane deferral."""
    monkeypatch.setattr(da_module, "AUTO_CLAUSE_MAX_SESSIONS", 0)
    with patch.object(da_module.subprocess, "run", _claude_ok()) as run:
        _run(world)
    run.assert_not_called()
    monkeypatch.setattr(da_module, "AUTO_CLAUSE_MAX_SESSIONS", 50)


def _still_deferred(world):
    return [r for r in _by_session(world["db"]).values()
            if r["deep_deferred_reason"] and r["deep_analysis_json"] is None]


def test_stored_no_lane_deferrals_count_against_the_cost_brake(auto_world, monkeypatch):
    _defer_all(auto_world, monkeypatch)
    monkeypatch.setattr(da_module, "AUTO_CLAUSE_MAX_SESSIONS", 2)
    run = _claude_ok()
    with patch.object(da_module.subprocess, "run", run):
        _run(auto_world)
    assert run.call_count <= 2
    assert len(_still_deferred(auto_world)) == 3 - run.call_count


def test_deferrals_and_new_sessions_share_one_brake_count(auto_world, monkeypatch):
    _defer_all(auto_world, monkeypatch)
    _write_session(auto_world["projects"], "-fabric-new", "s-open-new", cwd=auto_world["fabric"])
    monkeypatch.setattr(da_module, "AUTO_CLAUSE_MAX_SESSIONS", 3)
    with patch.object(da_module.subprocess, "run", _claude_ok()) as run:
        _run(auto_world)
    run.assert_not_called()
    assert len(_still_deferred(auto_world)) == 4


def test_deep_budget_counts_open_and_restricted_replay_calls(auto_world, monkeypatch):
    for n in range(3):
        _write_session(auto_world["projects"], f"-client{n}", f"s-client-{n}",
                       cwd=auto_world["client"] / "acme")
    monkeypatch.setenv("VNX_ANALYZER_RESTRICTED_CLAUDE_CAP", "0")
    _defer_all(auto_world, monkeypatch)
    assert len(_still_deferred(auto_world)) == 6
    monkeypatch.delenv("VNX_ANALYZER_RESTRICTED_CLAUDE_CAP")
    # Open rows replay first, so calls that go uncharged would leave room for the restricted ones.
    with sqlite3.connect(auto_world["db"]) as conn:
        conn.execute("UPDATE session_analytics SET session_date = CASE WHEN session_id "
                     "LIKE 's-open-%' THEN '2026-10-02' ELSE '2026-10-01' END")
    conn.close()
    run = _claude_ok()
    with patch.object(da_module.subprocess, "run", run):
        _run(auto_world, deep_budget=4)
    assert run.call_count == 4
    left = _still_deferred(auto_world)
    assert len(left) == 2
    assert all(r["session_id"].startswith("s-client-") for r in left)


def test_budget_spent_mid_replay_keeps_the_rest_stored(auto_world, monkeypatch):
    _defer_all(auto_world, monkeypatch)
    run = _claude_ok()
    with patch.object(da_module.subprocess, "run", run):
        _run(auto_world, deep_budget=1)
    assert run.call_count == 1
    left = _still_deferred(auto_world)
    assert len(left) == 2
    assert {r["deep_deferred_reason"] for r in left} == {"no_eligible_lane"}


@pytest.mark.parametrize("reason,remaining,cap,expected", [
    ("no_eligible_lane", 1, "0", True),
    ("no_eligible_lane", 0, "5", False),
    ("cap", 1, "5", True),
    ("cap", 1, "0", False),
    ("budget", 0, "5", False),
    (None, 1, "0", False),
    ("", 1, "0", False),
    ("something_unknown", 1, "0", False),
])
def test_one_gate_decides_whether_a_replay_may_call_claude(monkeypatch, reason, remaining,
                                                           cap, expected):
    monkeypatch.setenv("VNX_ANALYZER_RESTRICTED_CLAUDE_CAP", cap)
    assert DeepAnalyzer().replay_may_call_claude(reason, remaining) is expected


def test_replay_call_is_charged_when_the_replay_raises_after_it(auto_world, monkeypatch):
    _defer_all(auto_world, monkeypatch)

    def _raise_after_call(self, result_text, lane):
        raise RuntimeError("replay broke after its claude call")

    monkeypatch.setattr(DeepAnalyzer, "_finish_result", _raise_after_call)
    run = _claude_ok()
    with patch.object(da_module.subprocess, "run", run):
        stats = _run(auto_world, deep_budget=1)
    assert run.call_count == 1
    assert stats.errors == 1
    assert len(_still_deferred(auto_world)) == 3
