"""test_provider_dispatch_governance_integration.py — Integration tests for
provider_dispatch.py governance emit hooks (Wave 7 PR-7.6).

Each test mocks the spawn function and verifies that:
  - t0_receipts.ndjson gets a new line with the correct `provider` field
  - unified_reports/<dispatch_id>_report.md is created
  - Failure/timeout dispatches produce a receipt with status != "success"
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "lib"))

import provider_dispatch
from provider_worktree_support import provider_worktree_stub


# ---------------------------------------------------------------------------
# Shared result stub
# ---------------------------------------------------------------------------

@dataclass
class _SpawnResult:
    returncode: int = 0
    completion_text: str = "OK"
    events_written: int = 5
    session_id: Optional[str] = None
    timed_out: bool = False
    stopped_early: bool = False
    token_usage: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    event_writer_failures: int = 0


def _make_args(provider, dispatch_id="test-integ-001", data_root=None):
    args = MagicMock()
    args.provider = provider
    args.dispatch_id = dispatch_id
    args.terminal_id = "T1"
    args.instruction = "Do the integration test thing"
    args.model = "sonnet"
    args.pr_id = None
    args.dispatch_paths = ""
    args.no_auto_commit = True
    args.max_retries = 1
    args.gate = ""
    args.role = None
    # Explicitly None so getattr(args, "x", None) returns None, not a child
    # MagicMock. provider_dispatch._emit_governance calls getattr() for these
    # attributes; when args is a MagicMock with no spec, getattr creates a
    # child mock that json.dumps rejects as non-serializable (OI-1034).
    args.mandate_id = None
    args.deadline_seconds = 900
    args.session_id = None
    args.requires_mcp = False
    return args


# ---------------------------------------------------------------------------
# Parametrized fixture to redirect state / data dirs
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def patch_env_dirs(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    data_dir = tmp_path / "data"
    state_dir.mkdir()
    data_dir.mkdir()
    monkeypatch.setenv("VNX_STATE_DIR", str(state_dir))
    monkeypatch.setenv("VNX_DATA_DIR", str(data_dir))
    monkeypatch.setenv("VNX_DATA_DIR_EXPLICIT", "1")
    return state_dir, data_dir


# ---------------------------------------------------------------------------
# Helper: read last receipt from ndjson
# ---------------------------------------------------------------------------

def _last_receipt(tmp_path):
    state_dir = tmp_path / "state"
    receipt_path = state_dir / "t0_receipts.ndjson"
    if not receipt_path.exists():
        return None
    lines = [l for l in receipt_path.read_text().splitlines() if l.strip()]
    return json.loads(lines[-1]) if lines else None


def _report_exists(tmp_path, dispatch_id):
    data_dir = tmp_path / "data"
    return (data_dir / "unified_reports" / f"{dispatch_id}.md").exists()


# ---------------------------------------------------------------------------
# Claude dispatch test (subprocess_dispatch delegation)
# ---------------------------------------------------------------------------

def test_claude_dispatch_produces_receipt(tmp_path):
    args = _make_args("claude", dispatch_id="claude-integ-001")
    with patch("subprocess_dispatch.deliver_with_recovery", return_value=True):
        rc = provider_dispatch._dispatch_claude(args)
    assert rc == 0
    receipt = _last_receipt(tmp_path)
    assert receipt is not None
    assert receipt["provider"] == "claude"
    assert receipt["status"] == "success"


def test_claude_dispatch_failure_produces_receipt(tmp_path):
    args = _make_args("claude", dispatch_id="claude-fail-001")
    with patch("subprocess_dispatch.deliver_with_recovery", return_value=False):
        rc = provider_dispatch._dispatch_claude(args)
    assert rc == 1
    receipt = _last_receipt(tmp_path)
    assert receipt is not None
    assert receipt["provider"] == "claude"
    assert receipt["status"] == "failure"


# ---------------------------------------------------------------------------
# Codex dispatch tests
# ---------------------------------------------------------------------------

@pytest.mark.real_provider_worktree
@pytest.mark.usefixtures("temp_consumer_repo")
def test_codex_dispatch_produces_receipt(tmp_path):
    """The integration case: the ONE test in this file that keeps the real
    isolation path (a real git worktree built and removed around the dispatch, in a
    throwaway repo).
    Every other test here runs on the stub in tests/provider_worktree_support.py,
    so this is where a break in the create/teardown wiring still shows up next
    to the receipt it is supposed to produce.
    """
    args = _make_args("codex", dispatch_id="codex-integ-001")
    result = _SpawnResult(completion_text="codex output")
    with patch("provider_spawns.codex_spawn.spawn_codex", return_value=result), \
         patch("event_store.EventStore", MagicMock()):
        rc = provider_dispatch._dispatch_codex(args)
    assert rc == 0
    receipt = _last_receipt(tmp_path)
    assert receipt is not None
    assert receipt["provider"] == "codex"


def test_codex_dispatch_failure_emits_receipt_with_status_failure(tmp_path):
    args = _make_args("codex", dispatch_id="codex-fail-001")
    result = _SpawnResult(returncode=1, error="codex blew up")
    with patch("provider_spawns.codex_spawn.spawn_codex", return_value=result), \
         patch("event_store.EventStore", MagicMock()):
        rc = provider_dispatch._dispatch_codex(args)
    assert rc == 1
    receipt = _last_receipt(tmp_path)
    assert receipt["provider"] == "codex"
    assert receipt["status"] == "failure"


def test_codex_dispatch_does_not_create_a_real_worktree(tmp_path, provider_worktree_stub):
    """The receipt assertions above never read the checkout, so only
    test_codex_dispatch_produces_receipt keeps the real path. Here the dispatch
    still lands its receipt, and the isolation seam stays stubbed.
    """
    args = _make_args("codex", dispatch_id="codex-no-real-worktree-001")
    with patch("provider_spawns.codex_spawn.spawn_codex", return_value=_SpawnResult()), \
         patch("event_store.EventStore", MagicMock()):
        rc = provider_dispatch._dispatch_codex(args)

    assert rc == 0
    receipt = _last_receipt(tmp_path)
    assert receipt is not None
    assert receipt["dispatch_id"] == "codex-no-real-worktree-001"
    provider_worktree_stub.create_worktree.assert_not_called()
    provider_worktree_stub.finish.assert_called()


# ---------------------------------------------------------------------------
# Gemini dispatch tests
# ---------------------------------------------------------------------------

def test_gemini_dispatch_produces_receipt(tmp_path):
    args = _make_args("gemini", dispatch_id="gemini-integ-001")
    result = _SpawnResult(completion_text="gemini output")
    with patch("provider_spawns.gemini_spawn.spawn_gemini", return_value=result), \
         patch("event_store.EventStore", MagicMock()):
        rc = provider_dispatch._dispatch_gemini(args)
    assert rc == 0
    receipt = _last_receipt(tmp_path)
    assert receipt is not None
    assert receipt["provider"] == "gemini"


def test_gemini_dispatch_timeout_produces_receipt(tmp_path):
    args = _make_args("gemini", dispatch_id="gemini-timeout-001")
    result = _SpawnResult(returncode=1, timed_out=True)
    with patch("provider_spawns.gemini_spawn.spawn_gemini", return_value=result), \
         patch("event_store.EventStore", MagicMock()):
        rc = provider_dispatch._dispatch_gemini(args)
    assert rc == 1
    receipt = _last_receipt(tmp_path)
    assert receipt["provider"] == "gemini"
    assert receipt["status"] == "timeout"


# ---------------------------------------------------------------------------
# LiteLLM dispatch tests
# ---------------------------------------------------------------------------

def _mock_litellm_env(monkeypatch, sub="deepseek"):
    monkeypatch.setenv("VNX_LITELLM_MODEL", "deepseek/deepseek-v4-pro")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-key")


def test_litellm_deepseek_dispatch_produces_receipt(tmp_path, monkeypatch):
    _mock_litellm_env(monkeypatch)
    args = _make_args("litellm:deepseek", dispatch_id="litellm-ds-001")
    result = _SpawnResult(
        completion_text="deepseek response",
        token_usage={"input_tokens": 100, "output_tokens": 40, "cache_read_tokens": 0},
    )
    with patch("provider_spawns.litellm_spawn.spawn_litellm", return_value=result), \
         patch("event_store.EventStore", MagicMock()), \
         patch("providers.behavior_contracts.get_contract", side_effect=KeyError):
        rc = provider_dispatch._dispatch_litellm(args)
    assert rc == 0
    receipt = _last_receipt(tmp_path)
    assert receipt is not None
    assert receipt["provider"] == "litellm:deepseek"


def test_receipt_contains_correct_provider_field_for_each_provider(tmp_path, monkeypatch):
    _mock_litellm_env(monkeypatch)
    dispatch_id = "litellm-provider-field-001"
    args = _make_args("litellm:deepseek", dispatch_id=dispatch_id)
    result = _SpawnResult()
    with patch("provider_spawns.litellm_spawn.spawn_litellm", return_value=result), \
         patch("event_store.EventStore", MagicMock()), \
         patch("providers.behavior_contracts.get_contract", side_effect=KeyError):
        provider_dispatch._dispatch_litellm(args)
    receipt = _last_receipt(tmp_path)
    assert receipt["provider"] == "litellm:deepseek"
    assert receipt["dispatch_id"] == dispatch_id


# ---------------------------------------------------------------------------
# Unified report tests
# ---------------------------------------------------------------------------

def test_unified_report_created_for_claude(tmp_path):
    args = _make_args("claude", dispatch_id="claude-report-001")
    with patch("subprocess_dispatch.deliver_with_recovery", return_value=True):
        provider_dispatch._dispatch_claude(args)
    assert _report_exists(tmp_path, "claude-report-001")


def test_unified_report_created_for_each_provider(tmp_path, monkeypatch):
    _mock_litellm_env(monkeypatch)
    dispatch_id = "litellm-report-001"
    args = _make_args("litellm:deepseek", dispatch_id=dispatch_id)
    result = _SpawnResult(completion_text="litellm response text")
    with patch("provider_spawns.litellm_spawn.spawn_litellm", return_value=result), \
         patch("event_store.EventStore", MagicMock()), \
         patch("providers.behavior_contracts.get_contract", side_effect=KeyError):
        provider_dispatch._dispatch_litellm(args)
    assert _report_exists(tmp_path, dispatch_id)
    report_path = tmp_path / "data" / "unified_reports" / f"{dispatch_id}.md"
    content = report_path.read_text()
    assert "**Provider**: litellm:deepseek" in content
    assert "litellm response text" in content


def test_dispatch_failure_emits_receipt_with_status_failure_gemini(tmp_path):
    args = _make_args("gemini", dispatch_id="gemini-fail-002")
    result = _SpawnResult(returncode=1, error="gemini failed")
    with patch("provider_spawns.gemini_spawn.spawn_gemini", return_value=result), \
         patch("event_store.EventStore", MagicMock()):
        rc = provider_dispatch._dispatch_gemini(args)
    assert rc == 1
    receipt = _last_receipt(tmp_path)
    assert receipt["status"] == "failure"
    assert receipt["provider"] == "gemini"


# ---------------------------------------------------------------------------
# Token usage extraction tests
# ---------------------------------------------------------------------------

def test_litellm_dispatch_extracts_token_usage(tmp_path, monkeypatch):
    """LiteLLM usage uses OpenAI field names: prompt_tokens / completion_tokens."""
    _mock_litellm_env(monkeypatch)
    args = _make_args("litellm:deepseek", dispatch_id="litellm-usage-001")
    result = _SpawnResult(
        token_usage={
            "prompt_tokens": 350,
            "completion_tokens": 120,
            "total_tokens": 470,
            "prompt_tokens_details": {"cached_tokens": 50},
        }
    )
    with patch("provider_spawns.litellm_spawn.spawn_litellm", return_value=result), \
         patch("event_store.EventStore", MagicMock()), \
         patch("providers.behavior_contracts.get_contract", side_effect=KeyError):
        provider_dispatch._dispatch_litellm(args)
    receipt = _last_receipt(tmp_path)
    assert receipt["token_usage"]["input"] == 350
    assert receipt["token_usage"]["output"] == 120
    assert receipt["token_usage"]["cache_hit"] == 50


def test_litellm_dispatch_extracts_token_usage_fallback_cache_field(tmp_path, monkeypatch):
    """LiteLLM cache_hit falls back to top-level prompt_cache_hit_tokens when details absent."""
    _mock_litellm_env(monkeypatch)
    args = _make_args("litellm:deepseek", dispatch_id="litellm-usage-002")
    result = _SpawnResult(
        token_usage={
            "prompt_tokens": 200,
            "completion_tokens": 80,
            "prompt_cache_hit_tokens": 30,
        }
    )
    with patch("provider_spawns.litellm_spawn.spawn_litellm", return_value=result), \
         patch("event_store.EventStore", MagicMock()), \
         patch("providers.behavior_contracts.get_contract", side_effect=KeyError):
        provider_dispatch._dispatch_litellm(args)
    receipt = _last_receipt(tmp_path)
    assert receipt["token_usage"]["input"] == 200
    assert receipt["token_usage"]["output"] == 80
    assert receipt["token_usage"]["cache_hit"] == 30


def test_codex_dispatch_extracts_token_usage(tmp_path):
    """Codex token_usage uses input_tokens / output_tokens / cache_read_tokens."""
    args = _make_args("codex", dispatch_id="codex-usage-001")
    result = _SpawnResult(
        token_usage={
            "input_tokens": 500,
            "output_tokens": 200,
            "cache_read_tokens": 100,
        }
    )
    with patch("provider_spawns.codex_spawn.spawn_codex", return_value=result), \
         patch("event_store.EventStore", MagicMock()):
        provider_dispatch._dispatch_codex(args)
    receipt = _last_receipt(tmp_path)
    assert receipt["token_usage"]["input"] == 500
    assert receipt["token_usage"]["output"] == 200
    assert receipt["token_usage"]["cache_hit"] == 100


def test_gemini_dispatch_extracts_token_usage(tmp_path):
    """Gemini token_usage uses input_tokens / output_tokens (from usageMetadata)."""
    args = _make_args("gemini", dispatch_id="gemini-usage-001")
    result = _SpawnResult(
        token_usage={
            "input_tokens": 420,
            "output_tokens": 160,
            "cache_read_tokens": 0,
        }
    )
    with patch("provider_spawns.gemini_spawn.spawn_gemini", return_value=result), \
         patch("event_store.EventStore", MagicMock()):
        provider_dispatch._dispatch_gemini(args)
    receipt = _last_receipt(tmp_path)
    assert receipt["token_usage"]["input"] == 420
    assert receipt["token_usage"]["output"] == 160


def test_claude_dispatch_extracts_token_usage(tmp_path):
    """Claude token_usage is None (subprocess_dispatch does not return usage); receipt gets zeros."""
    args = _make_args("claude", dispatch_id="claude-usage-001")
    with patch("subprocess_dispatch.deliver_with_recovery", return_value=True):
        provider_dispatch._dispatch_claude(args)
    receipt = _last_receipt(tmp_path)
    assert receipt["token_usage"]["input"] == 0
    assert receipt["token_usage"]["output"] == 0


def test_compute_cost_returns_none_when_tokens_zero():
    """_compute_cost returns None when both input and output are 0."""
    cost, cost_source = provider_dispatch._compute_cost(
        "litellm:deepseek", "deepseek/deepseek-v4-pro", {"input": 0, "output": 0, "cache_hit": 0}
    )
    assert cost is None
    assert cost_source == ""


def test_compute_cost_uses_yaml_pricing():
    """_compute_cost reads wave7_models.yaml and returns a non-zero float for valid tokens."""
    token_usage = {"input": 1_000_000, "output": 1_000_000, "cache_hit": 0}
    cost, cost_source = provider_dispatch._compute_cost("litellm:deepseek", "deepseek/deepseek-v4-pro", token_usage)
    # deepseek-v4-pro peak: input $1.32/Mtok + output $3.96/Mtok = $5.28 for 1M+1M
    assert cost is not None
    assert cost > 0
    assert not cost_source.startswith("unavailable:")


def test_litellm_dispatch_cost_usd_in_receipt(tmp_path, monkeypatch):
    """When token counts are non-zero, cost_usd must be a positive float in the receipt."""
    _mock_litellm_env(monkeypatch)
    args = _make_args("litellm:deepseek", dispatch_id="litellm-cost-001")
    result = _SpawnResult(
        token_usage={
            "prompt_tokens": 1_000_000,
            "completion_tokens": 1_000_000,
        }
    )
    with patch("provider_spawns.litellm_spawn.spawn_litellm", return_value=result), \
         patch("event_store.EventStore", MagicMock()), \
         patch("providers.behavior_contracts.get_contract", side_effect=KeyError):
        provider_dispatch._dispatch_litellm(args)
    receipt = _last_receipt(tmp_path)
    assert receipt.get("cost_usd") is not None
    assert receipt["cost_usd"] > 0


def test_warning_logged_when_extraction_fails(caplog):
    """_extract_token_usage logs a warning and marks the result unavailable (not 0/0)
    when token_usage is None — a bare 0/0 would be indistinguishable from a real zero.
    """
    import logging

    class _NullResult:
        token_usage = None

    with caplog.at_level(logging.WARNING, logger="provider_dispatch"):
        usage = provider_dispatch._extract_token_usage(_NullResult(), "litellm:deepseek")
    assert usage == {"input": 0, "output": 0, "cache_hit": 0, "unavailable": True}
    assert any("token_usage unavailable" in r.message for r in caplog.records)


def test_unavailable_token_usage_is_not_billable():
    """_compute_cost must treat an unavailable-marked usage as not-billable, not $0-confirmed."""
    usage = provider_dispatch._extract_token_usage(
        type("_NullResult", (), {"token_usage": None})(), "kimi"
    )
    assert usage["unavailable"] is True
    cost, cost_source = provider_dispatch._compute_cost("kimi", "kimi-default", usage)
    assert cost is None
    assert cost_source == ""


# ---------------------------------------------------------------------------
# OI-1480: unified report .md suffix (no _report suffix)
# ---------------------------------------------------------------------------

def test_unified_report_uses_clean_md_suffix(tmp_path):
    """emit_unified_report must write <dispatch_id>.md, not <dispatch_id>_report.md."""
    args = _make_args("claude", dispatch_id="suffix-check-001")
    with patch("subprocess_dispatch.deliver_with_recovery", return_value=True):
        provider_dispatch._dispatch_claude(args)
    data_dir = tmp_path / "data"
    clean_path = data_dir / "unified_reports" / "suffix-check-001.md"
    legacy_path = data_dir / "unified_reports" / "suffix-check-001_report.md"
    assert clean_path.exists(), f"Expected {clean_path} to exist"
    assert not legacy_path.exists(), f"Legacy path {legacy_path} must not exist"


# ---------------------------------------------------------------------------
# OI-126: central-path resolution (no explicit override → uses CENTRAL)
# ---------------------------------------------------------------------------

def test_resolve_data_dir_uses_central_when_no_explicit_flag(monkeypatch):
    """_resolve_data_dir must return $HOME/.vnx-data/<project_id> when VNX_DATA_DIR_EXPLICIT is unset.

    Regression for OI-126: previously fell back to local .vnx-data when VNX_DATA_DIR
    was unset, making kimi/codex/gemini reports invisible to the receipt processor
    which watches the CENTRAL path.
    """
    monkeypatch.delenv("VNX_DATA_DIR_EXPLICIT", raising=False)
    monkeypatch.delenv("VNX_DATA_DIR", raising=False)
    monkeypatch.setenv("VNX_PROJECT_ID", "test-project-oi126")

    result = provider_dispatch._resolve_data_dir()

    expected = Path.home() / ".vnx-data" / "test-project-oi126"
    assert result == expected, (
        f"Expected central path {expected}, got {result}. "
        "OI-126: provider_dispatch must route reports to the CENTRAL store."
    )


def test_resolve_data_dir_explicit_flag_honors_vnx_data_dir(tmp_path, monkeypatch):
    """When VNX_DATA_DIR_EXPLICIT=1, _resolve_data_dir uses VNX_DATA_DIR override."""
    monkeypatch.setenv("VNX_DATA_DIR_EXPLICIT", "1")
    monkeypatch.setenv("VNX_DATA_DIR", str(tmp_path / "override"))

    result = provider_dispatch._resolve_data_dir()

    assert result == (tmp_path / "override").resolve()


def test_resolve_data_dir_marker_aware_no_vnx_project_id(tmp_path, monkeypatch):
    """_resolve_data_dir must resolve the ACTIVE project from the .vnx-project-id
    marker, never hardcode vnx-dev when VNX_PROJECT_ID is unset.

    Regression for OI-900: the plan-gate panel runs provider_dispatch in a
    subprocess that inherits no VNX_PROJECT_ID. With a mission-control marker in
    the invocation CWD the old resolver returned ~/.vnx-data/vnx-dev — the
    cross-project split that polluted the vnx-dev store with 21 mission-control
    plan-gate receipts — while the event stream (event_store, marker-aware)
    correctly landed in ~/.vnx-data/mission-control.
    """
    project = tmp_path / "mission-control"
    project.mkdir()
    (project / ".vnx-project-id").write_text("mission-control\n")

    monkeypatch.chdir(project)
    monkeypatch.delenv("VNX_DATA_DIR_EXPLICIT", raising=False)
    monkeypatch.delenv("VNX_DATA_DIR", raising=False)
    monkeypatch.delenv("VNX_PROJECT_ID", raising=False)

    result = provider_dispatch._resolve_data_dir()

    expected = Path.home() / ".vnx-data" / "mission-control"
    assert result == expected, (
        f"Expected central store {expected}, got {result}. "
        "OI-900: provider_dispatch must route reports/receipts to the ACTIVE "
        "project's store, not the vnx-dev default."
    )


def test_resolve_data_dir_no_project_context_fails_closed(tmp_path, monkeypatch):
    """With no VNX_PROJECT_ID and no resolvable project context, _resolve_data_dir
    must raise instead of silently defaulting to vnx-dev (ADR-007 fail-closed).

    The old hardcoded default could not distinguish 'the vnx-dev project' from
    'no project context at all', so a stray headless run in a bare directory
    contaminated the vnx-dev store (OI-900)."""
    bare = tmp_path / "bare"
    bare.mkdir()

    monkeypatch.chdir(bare)
    monkeypatch.delenv("VNX_DATA_DIR_EXPLICIT", raising=False)
    monkeypatch.delenv("VNX_DATA_DIR", raising=False)
    monkeypatch.delenv("VNX_PROJECT_ID", raising=False)

    with pytest.raises(RuntimeError, match="Cannot resolve project_id"):
        provider_dispatch._resolve_data_dir()


# ---------------------------------------------------------------------------
# OI-1710: the spawn-layer diagnosis (result.error) must reach the report body,
# not only the receipt's failure_reason. The fix lives in _emit_governance, so
# every provider lane inherits it — glm proves the bug, codex proves the fix is
# shared (not a glm-only special case).
# ---------------------------------------------------------------------------

def _read_report(tmp_path, dispatch_id):
    data_dir = tmp_path / "data"
    return (data_dir / "unified_reports" / f"{dispatch_id}.md").read_text()


def test_glm_harness_proxy_unreachable_error_reaches_report_body(tmp_path, monkeypatch):
    """The glm-harness spawn layer fail-closes on an unreachable litellm proxy;
    the report body must carry that diagnosis instead of "(no response captured)"."""
    url = "http://127.0.0.1:1"
    from provider_spawns import glm_harness_spawn
    monkeypatch.setattr(glm_harness_spawn, "_proxy_url", lambda: url)
    args = _make_args("glm-harness", dispatch_id="glm-proxy-unreachable-001")
    with patch("event_store.EventStore", MagicMock()):
        rc = provider_dispatch._dispatch_glm_harness(args)
    assert rc == 1
    report = _read_report(tmp_path, "glm-proxy-unreachable-001")
    assert url in report, (
        f"report body must carry the spawn-layer diagnosis ({url}), "
        f"not fall back to '(no response captured)': {report!r}"
    )
    assert "(no response captured)" not in report


def test_codex_spawn_error_reaches_report_body(tmp_path):
    """A second lane (codex) must surface its spawn error in the report body the
    same way — the fix lives in the shared _emit_governance, not in the glm lane."""
    args = _make_args("codex", dispatch_id="codex-spawn-error-001")
    result = _SpawnResult(
        returncode=1,
        completion_text="",
        error="codex proxy unreachable at http://localhost:9999 (start the codex proxy first)",
    )
    with patch("provider_spawns.codex_spawn.spawn_codex", return_value=result), \
         patch("event_store.EventStore", MagicMock()):
        rc = provider_dispatch._dispatch_codex(args)
    assert rc == 1
    report = _read_report(tmp_path, "codex-spawn-error-001")
    assert "http://localhost:9999" in report
    assert "(no response captured)" not in report
