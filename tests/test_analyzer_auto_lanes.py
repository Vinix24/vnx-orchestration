"""config-een-oppervlak PR-4b: the analyzer default is ``auto``, Ollama gets one preflight per run,
and a session with no eligible lane is deferred (``no_eligible_lane``), not failed.

Claude is patched as an external process (``subprocess.run``); Ollama is a host on a closed port or a
patched ``/api/tags`` answer. Nothing starts a real provider.
"""

import json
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
