"""R7b: a review seat is passed over for the builder's MODEL, not for its vendor (dispatch dlv-b4de838ac1ec).

Operator decision 2026-10-22 (evening), refining R7: a seat never gets a
reviewer that runs the same model as the builder. A reviewer of the same
vendor on a different model may take the seat, so a ``deepseek-flash`` build can
be read by ``deepseek_gate`` on ``deepseek-v4-pro`` (seat 2 since 2026-11-11).

The decision code runs for real: specs are files on disk, the reviewer's model
comes from ``gate_lane_contract.gate_model`` (env var, else default), the
comparison from ``model_normalizer``. The one walk test goes through
``request_reviews`` on a real store.
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

VNX_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VNX_ROOT / "scripts"))
sys.path.insert(0, str(VNX_ROOT / "scripts" / "lib"))

import gate_lane_contract
import gate_recorder
import config_global
import config_registry
import config_runtime
import config_store_db
import review_vendor
from providers import model_normalizer, provider_registry

_MODEL_ENVS = (
    "VNX_DEEPSEEK_GATE_MODEL", "VNX_CLAUDE_GATE_MODEL", "VNX_KIMI_GATE_MODEL", "VNX_GLM_GATE_MODEL",
    "VNX_CODEX_HEADLESS_MODEL", "VNX_CODEX_MODEL",
)
KEY = "VNX_REVIEW_SAME_MODEL_GATES"
OVERRIDE = "VNX_OVERRIDE_REVIEW_SAME_MODEL_GATES"
NEVER = "builder_vendor_never_reviews_itself"


@pytest.fixture(autouse=True)
def _clean_model_env(monkeypatch, tmp_path):
    for name in (*_MODEL_ENVS, KEY, OVERRIDE):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config_registry, "_db_resolver", None)
    monkeypatch.setattr(config_registry, "_default_project_id", None)
    monkeypatch.setattr(config_runtime, "_wired_for", {})
    monkeypatch.setenv("VNX_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("VNX_PROJECT_ID", "r7b")


def _receipt(tmp_path: Path, dispatch_id: str, **fields) -> None:
    ledger = tmp_path / "state" / "t0_receipts.ndjson"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with ledger.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"event_type": "task_complete", "dispatch_id": dispatch_id, **fields}) + "\n")


REAL_GH_VIEW = gate_recorder._gh_pr_view_json  # before the offline guard wraps it


def _builder(
    tmp_path: Path, provider: str, model: str, dispatch_id: str = "dlv-built", receipt_model: str = "",
) -> review_vendor.BuilderVendor:
    bundle = tmp_path / "dispatches" / "active" / dispatch_id
    bundle.mkdir(parents=True, exist_ok=True)
    (bundle / "dispatch-spec.json").write_text(json.dumps({"provider": provider, "model": model}), encoding="utf-8")
    if receipt_model:
        _receipt(tmp_path, dispatch_id, provider=provider, model=receipt_model)
    return review_vendor.resolve_builder_vendor(dispatch_id, data_dir=tmp_path)


# ---------------------------------------------------------------------------
# The reviewer's model: one function, no second table
# ---------------------------------------------------------------------------


class TestGateModel:
    @pytest.mark.parametrize("gate,default", [
        ("deepseek_gate", "deepseek-v4-pro"), ("claude_gate", "sonnet"),
        ("kimi_gate", "kimi-k3"), ("glm_gate", "glm-5.2"),
    ])
    def test_the_default_comes_from_model_defaults(self, gate, default):
        assert gate_lane_contract.gate_model(gate) == default == gate_lane_contract.MODEL_DEFAULTS[gate][1]

    def test_the_env_var_wins_at_decision_time(self, monkeypatch):
        monkeypatch.setenv("VNX_DEEPSEEK_GATE_MODEL", " deepseek-v4-pro ")
        assert gate_lane_contract.gate_model("deepseek_gate") == "deepseek-v4-pro"

    def test_codex_reads_the_override_then_the_registry_default(self, monkeypatch):
        assert gate_lane_contract.gate_model("codex_gate") == provider_registry.resolve_codex_model()
        monkeypatch.setenv("VNX_CODEX_MODEL", "gpt-x")
        assert gate_lane_contract.gate_model("codex_gate") == "gpt-x"

    def test_codex_with_an_unreadable_registry_has_no_model(self):
        with patch.object(
            provider_registry, "resolve_codex_model", side_effect=provider_registry.CodexModelResolutionError("x"),
        ):
            assert gate_lane_contract.gate_model("codex_gate") is None

    @pytest.mark.parametrize("gate", ["ci_gate", "wiring_gate", "claude_github_optional", "not_a_gate"])
    def test_a_gate_that_calls_no_model_has_none(self, gate):
        assert gate_lane_contract.gate_model(gate) is None


def _registry_spellings():
    """``(spelling, target key)`` for every name the shipped registry gives a model.

    Per entry: its key, its ``litellm_name`` and ``cli_model_arg`` (as written
    and without the routing prefix before the last ``/``) and every name in its
    ``aliases``. The target is the entry's ``served_by`` when it has one, else
    its own key. Read from the registry file, so a model added there is covered
    without touching this test.
    """
    pairs = []
    for section, cfg in provider_registry.load().items():
        for key, entry in cfg.models.items():
            target = entry.served_by or key
            names = {key, *entry.aliases}
            for value in (entry.litellm_name, entry.cli_model_arg):
                if value:
                    names.update({value, value.rsplit("/", 1)[-1]})
            pairs.extend((name, target, f"{section}/{key}") for name in sorted(names))
    return pairs


def _keys_without_a_serving_model():
    """Registry keys no entry of which says what answers it: no litellm_name, cli_model_arg or served_by."""
    has_one = {}
    for cfg in provider_registry.load().values():
        for key, entry in cfg.models.items():
            has_one[key] = has_one.get(key, False) or bool(entry.served_by or entry.litellm_name or entry.cli_model_arg)
    return sorted(key for key, known in has_one.items() if not known)


@pytest.fixture(autouse=True)
def _isolate_model_normalizer_caches(monkeypatch):
    """Build the normalizer's tables from the shipped registry for every test here.

    The normalizer keeps them per process, from whichever registry
    ``provider_registry`` pointed at on the first call; a tmp-registry test that
    ran earlier in the worker would otherwise decide these comparisons. The
    monkeypatch restores the values it found at teardown, so nothing built here
    is left behind either.
    """
    for name in ("_registry_cache", "_alias_cache", "_keys_cache"):
        monkeypatch.setattr(model_normalizer, name, None)


class TestComparableModelName:
    def test_the_phased_out_name_is_the_model_that_serves_it(self):
        assert model_normalizer.comparable_model_name("deepseek-v4-flash") == "deepseek-flash"
        assert model_normalizer.comparable_model_name("deepseek/deepseek-v4-flash") == "deepseek-flash"
        assert model_normalizer.comparable_model_name("deepseek-flash") == "deepseek-flash"

    def test_the_ledger_normalizer_keeps_the_name_that_was_called(self):
        assert model_normalizer.normalize_model_name("deepseek-v4-flash") == "deepseek-v4-flash"

    @pytest.mark.parametrize("alias,target", [
        ("sonnet", "claude-sonnet-5-6"), ("sonnet", "sonnet-5-6"), ("sonnet", "anthropic/claude-sonnet-5-6"),
        ("opus", "claude-opus-4-8"), ("opus", "opus-4-8"),
        ("haiku", "haiku-4-5"), ("haiku", "claude-haiku-4-5"), ("haiku", "claude-haiku-4-5-20251001"),
        ("deepseek-v4-pro", "deepseek-v4-pro-default"), ("deepseek-v4-pro", "deepseek/deepseek-v4-pro"),
        ("kimi-k3", "kimi-code/k3"), ("kimi-k2-7", "kimi-code/kimi-for-coding"), ("kimi-k2-7", "kimi-for-coding"),
        ("kimi-k2-6", "moonshot/kimi-k2.6"),
        ("glm-5.2", "openrouter/z-ai/glm-5.2"), ("glm-5.2", "z-ai/glm-5.2"),
        ("gpt-6-astra", "openai/gpt-6-astra"),
    ])
    def test_the_alias_families_compare_equal(self, alias, target):
        """The codex finding on #2182: `sonnet` and the id it serves compared unequal."""
        served = model_normalizer.comparable_model_name(alias)
        assert served and served == model_normalizer.comparable_model_name(target)

    @pytest.mark.parametrize("one,other", [
        ("sonnet", "sonnet-5"), ("sonnet", "sonnet-5-5"), ("opus", "opus-5-5"), ("opus-5", "opus-5-5"), ("sonnet", "opus"),
        ("deepseek-flash", "deepseek-v4-pro"), ("kimi-k3", "kimi-k2-7"), ("glm-5.3", "glm-5.3-flash"),
    ])
    def test_different_serving_models_stay_apart(self, one, other):
        assert model_normalizer.comparable_model_name(one) != model_normalizer.comparable_model_name(other)

    def test_every_registry_alias_compares_equal_to_its_target(self):
        spellings = _registry_spellings()
        assert len(spellings) > 40
        unresolved = set(_keys_without_a_serving_model())
        mismatched = [
            (where, name, target)
            for name, target, where in spellings
            if target not in unresolved and (
                not model_normalizer.comparable_model_name(target)
                or model_normalizer.comparable_model_name(name) != model_normalizer.comparable_model_name(target)
            )
        ]
        assert mismatched == []

    def test_a_key_the_registry_names_no_serving_model_for_is_unresolved(self):
        unresolved = _keys_without_a_serving_model()
        assert "kimi-default" in unresolved
        assert all(model_normalizer.comparable_model_name(key) == "" for key in unresolved)

    @pytest.mark.parametrize("name", [
        None, "", "unknown", "default", "kimi", "deepseek", "claude-sonnet-9", "claude-sonnet-4-6",
        "deepseek-v4-flash-vision-exp", "claude-sonnet-5-5-20261001", "gpt-x",
    ])
    def test_a_name_the_registry_does_not_resolve_is_empty(self, name):
        assert model_normalizer.comparable_model_name(name) == ""

    def test_the_normalizer_reads_the_registry_aliases(self):
        assert model_normalizer.normalize_model_name("haiku-4-5") == "haiku"


class TestServedBy:
    def _write(self, tmp_path: Path, served_by: str) -> Path:
        path = tmp_path / "registry.yaml"
        path.write_text(
            "providers:\n"
            "  deepseek_harness:\n"
            "    enabled: true\n"
            "    api_key_env: X\n"
            "    models:\n"
            "      deepseek-flash: {litellm_name: '', cli_model_arg: deepseek-flash, cost_input_per_mtok: 1,"
            " cost_output_per_mtok: 1, max_tokens: 1, supports_streaming: true, supports_tool_calls: true}\n"
            f"      deepseek-v4-flash: {{litellm_name: '', cli_model_arg: deepseek-v4-flash, served_by: {served_by!r},"
            " cost_input_per_mtok: 1, cost_output_per_mtok: 1, max_tokens: 1, supports_streaming: true,"
            " supports_tool_calls: true}\n",
            encoding="utf-8",
        )
        return path

    def test_the_shipped_registry_says_who_serves_the_phased_out_flash(self):
        registry = provider_registry.load()
        assert registry["deepseek_harness"].models["deepseek-v4-flash"].served_by == "deepseek-flash"
        assert registry["deepseek"].models["deepseek-v4-flash"].served_by == "deepseek-flash"
        assert registry["deepseek_harness"].models["deepseek-flash"].served_by is None

    def test_a_served_by_that_names_a_registry_key_loads(self, tmp_path):
        registry = provider_registry.load(self._write(tmp_path, "deepseek-flash"))
        assert registry["deepseek_harness"].models["deepseek-v4-flash"].served_by == "deepseek-flash"

    @pytest.mark.parametrize("served_by", ["deepseek-v4.1-flash", "deepseek-v4-flash", ""])
    def test_a_served_by_that_names_no_other_key_fails_the_load(self, tmp_path, served_by):
        with pytest.raises(ValueError, match="served_by"):
            provider_registry.load(self._write(tmp_path, served_by))


# ---------------------------------------------------------------------------
# The hop
# ---------------------------------------------------------------------------


class TestModelMatchHop:
    def test_codex_same_model_is_allowed_by_hand_only(self, tmp_path, monkeypatch):
        monkeypatch.setenv(KEY, "codex_gate")
        builder = _builder(tmp_path, "codex", "gpt-6-astra")
        assert review_vendor.vendor_match_hop("codex_gate", builder) is None

    def test_same_vendor_other_model_is_not_passed_over(self, tmp_path, monkeypatch):
        monkeypatch.setenv("VNX_DEEPSEEK_GATE_MODEL", "deepseek-v4-pro")
        builder = _builder(tmp_path, "deepseek-harness", "deepseek-flash")
        assert review_vendor.vendor_match_hop("deepseek_gate", builder) is None

    def test_same_vendor_same_model_is_passed_over(self, tmp_path):
        builder = _builder(tmp_path, "deepseek-harness", "deepseek-v4-pro")
        hop = review_vendor.vendor_match_hop("deepseek_gate", builder)
        assert hop is not None
        assert hop["reason"] == "model_matches_builder"
        assert hop["builder_model"] == "deepseek-v4-pro" and hop["reviewer_model"] == "deepseek-v4-pro"

    def test_the_phased_out_name_is_the_same_model(self, tmp_path, monkeypatch):
        monkeypatch.setenv("VNX_DEEPSEEK_GATE_MODEL", "deepseek-flash")
        builder = _builder(tmp_path, "deepseek-harness", "deepseek-v4-flash")
        hop = review_vendor.vendor_match_hop("deepseek_gate", builder)
        assert hop is not None and hop["reason"] == "model_matches_builder"

    def test_a_placeholder_spec_reads_the_model_from_the_receipt(self, tmp_path, monkeypatch):
        builder = _builder(tmp_path, "deepseek-harness", "default", receipt_model="deepseek-flash")
        assert builder.effective_model == "deepseek-flash"
        monkeypatch.setenv("VNX_DEEPSEEK_GATE_MODEL", "deepseek-flash")
        hop = review_vendor.vendor_match_hop("deepseek_gate", builder)
        assert hop is not None and hop["reason"] == "model_matches_builder"

    def test_a_placeholder_spec_with_a_receipt_on_v4_pro_admits_the_gate_on_flash(self, tmp_path, monkeypatch):
        builder = _builder(tmp_path, "deepseek-harness", "default", receipt_model="deepseek-v4-pro")
        monkeypatch.setenv("VNX_DEEPSEEK_GATE_MODEL", "deepseek-flash")
        assert review_vendor.vendor_match_hop("deepseek_gate", builder) is None

    def test_the_receipt_not_the_review_environment_decides(self, tmp_path, monkeypatch):
        monkeypatch.setenv("VNX_DEEPSEEK_GATE_MODEL", "deepseek-flash")
        builder = _builder(tmp_path, "deepseek-harness", "default", receipt_model="deepseek-v4-pro")
        assert builder.effective_model == "deepseek-v4-pro"
        assert review_vendor.vendor_match_hop("deepseek_gate", builder) is None

    def test_model_resolved_wins_over_model_and_the_latest_receipt_wins(self, tmp_path):
        _receipt(tmp_path, "dlv-built", model="deepseek-flash")
        _receipt(tmp_path, "dlv-other", model="deepseek-v4-pro")
        _receipt(tmp_path, "dlv-built", model="sonnet", model_resolved="claude-sonnet-5-5")
        builder = _builder(tmp_path, "claude", "default")
        assert builder.effective_model == "claude-sonnet-5-5"

    def test_a_placeholder_spec_without_a_receipt_is_passed_over_as_unknown(self, tmp_path, monkeypatch):
        monkeypatch.setenv("VNX_DEEPSEEK_GATE_MODEL", "deepseek-v4-pro")
        builder = _builder(tmp_path, "deepseek-harness", "default")
        assert builder.effective_model == ""
        hop = review_vendor.vendor_match_hop("deepseek_gate", builder)
        assert hop["reason"] == "model_unknown_for_same_vendor"
        assert "the builder model is unknown" in hop["detail"]

    def test_a_receipt_with_a_sentinel_model_is_unknown(self, tmp_path):
        builder = _builder(tmp_path, "deepseek-harness", "default", receipt_model="unknown")
        assert builder.effective_model == ""

    @pytest.mark.parametrize("placeholder", ["", "auto", "none"])
    def test_every_placeholder_reads_the_receipt(self, tmp_path, placeholder):
        builder = _builder(tmp_path, "deepseek-harness", placeholder, receipt_model="deepseek-flash")
        assert builder.effective_model == "deepseek-flash"

    @pytest.mark.parametrize("sentinel", ["unknown", "null", "n/a", "-"])
    def test_a_sentinel_spec_model_is_unknown_even_with_a_receipt(self, tmp_path, monkeypatch, sentinel):
        monkeypatch.setenv("VNX_DEEPSEEK_GATE_MODEL", "deepseek-v4-pro")
        builder = _builder(tmp_path, "deepseek-harness", sentinel, receipt_model="deepseek-flash")
        assert builder.effective_model == ""
        assert review_vendor.vendor_match_hop("deepseek_gate", builder)["reason"] == "model_unknown_for_same_vendor"

    @pytest.mark.parametrize("sentinel", ["unknown", "null"])
    def test_a_reviewer_model_that_resolves_to_a_sentinel_is_passed_over(self, tmp_path, monkeypatch, sentinel):
        builder = _builder(tmp_path, "deepseek-harness", "deepseek-flash")
        monkeypatch.setenv("VNX_DEEPSEEK_GATE_MODEL", sentinel)
        hop = review_vendor.vendor_match_hop("deepseek_gate", builder)
        assert hop["reason"] == "model_unknown_for_same_vendor"
        assert "the reviewer model is unknown" in hop["detail"]

    def test_opus_build_is_read_by_claude_gate_on_sonnet(self, tmp_path):
        builder = _builder(tmp_path, "claude", "opus")
        assert review_vendor.vendor_match_hop("claude_gate", builder) is None

    def test_sonnet_build_is_not_read_by_claude_gate_on_sonnet(self, tmp_path):
        builder = _builder(tmp_path, "claude", "sonnet")
        assert review_vendor.vendor_match_hop("claude_gate", builder)["reason"] == "model_matches_builder"

    def test_a_claude_sonnet_5_6_build_is_not_read_by_claude_gate_on_sonnet(self, tmp_path):
        """Codex on #2182: the registry serves `sonnet` with claude-sonnet-5-6, so this is self-review."""
        builder = _builder(tmp_path, "claude", "claude-sonnet-5-6")
        hop = review_vendor.vendor_match_hop("claude_gate", builder)
        assert hop is not None
        assert hop["reason"] == "model_matches_builder"
        assert hop["builder_model"] == "claude-sonnet-5-6" and hop["reviewer_model"] == "sonnet"
        assert "sonnet-5-6" in hop["detail"]

    def test_a_placeholder_build_whose_receipt_resolved_sonnet_5_6_is_not_read_on_sonnet(self, tmp_path):
        _receipt(tmp_path, "dlv-built", model="sonnet", model_resolved="sonnet-5-6")
        builder = _builder(tmp_path, "claude", "default")
        assert builder.effective_model == "sonnet-5-6"
        assert review_vendor.vendor_match_hop("claude_gate", builder)["reason"] == "model_matches_builder"

    @pytest.mark.parametrize("provider,model,gate,env,reviewer", [
        ("claude", "opus", "claude_gate", "VNX_CLAUDE_GATE_MODEL", "claude-opus-4-8"),
        ("claude", "haiku-4-5", "claude_gate", "VNX_CLAUDE_GATE_MODEL", "haiku"),
        ("deepseek-harness", "deepseek-v4-pro-default", "deepseek_gate", "VNX_DEEPSEEK_GATE_MODEL", "deepseek-v4-pro"),
        ("deepseek-harness", "deepseek/deepseek-v4-flash", "deepseek_gate", "VNX_DEEPSEEK_GATE_MODEL", "deepseek-flash"),
        ("kimi", "kimi-code/k3", "kimi_gate", "VNX_KIMI_GATE_MODEL", "kimi-k3"),
        ("glm", "openrouter/z-ai/glm-5.2", "glm_gate", "VNX_GLM_GATE_MODEL", "glm-5.2"),
    ])
    def test_an_alias_of_the_reviewers_model_is_passed_over_in_every_family(
        self, tmp_path, monkeypatch, provider, model, gate, env, reviewer,
    ):
        monkeypatch.setenv(KEY, "")  # Strict R7b still compares aliases in every family.
        monkeypatch.setenv(env, reviewer)
        hop = review_vendor.vendor_match_hop(gate, _builder(tmp_path, provider, model))
        assert hop is not None and hop["reason"] == "model_matches_builder"

    def test_a_builder_model_the_registry_does_not_resolve_fails_closed(self, tmp_path):
        builder = _builder(tmp_path, "claude", "claude-sonnet-9")
        hop = review_vendor.vendor_match_hop("claude_gate", builder)
        assert hop["reason"] == "model_unknown_for_same_vendor"
        assert "the builder model 'claude-sonnet-9' does not resolve" in hop["detail"]

    def test_a_reviewer_model_the_registry_does_not_resolve_fails_closed(self, tmp_path, monkeypatch):
        monkeypatch.setenv("VNX_CLAUDE_GATE_MODEL", "claude-sonnet-9")
        hop = review_vendor.vendor_match_hop("claude_gate", _builder(tmp_path, "claude", "opus"))
        assert hop["reason"] == "model_unknown_for_same_vendor"
        assert "the reviewer model 'claude-sonnet-9' does not resolve" in hop["detail"]

    def test_a_kimi_default_build_is_not_read_by_kimi_gate(self, tmp_path):
        """The registry names no model behind `kimi-default`, so it cannot be shown to differ from kimi-k3."""
        hop = review_vendor.vendor_match_hop("kimi_gate", _builder(tmp_path, "kimi", "kimi-default"))
        assert hop["reason"] == "model_unknown_for_same_vendor"
        assert "'kimi-default'" in hop["detail"]

    def test_an_unresolved_name_of_another_vendor_passes_nobody_over(self, tmp_path):
        builder = _builder(tmp_path, "claude", "claude-sonnet-9")
        for gate in ("codex_gate", "kimi_gate", "deepseek_gate", "glm_gate"):
            assert review_vendor.vendor_match_hop(gate, builder) is None

    def test_an_unknown_builder_model_in_the_same_vendor_fails_closed(self, tmp_path):
        builder = _builder(tmp_path, "claude", "default")
        assert builder.effective_model == ""
        hop = review_vendor.vendor_match_hop("claude_gate", builder)
        assert hop["reason"] == "model_unknown_for_same_vendor"
        assert "the builder model is unknown" in hop["detail"]

    def test_an_unknown_reviewer_model_in_the_same_vendor_fails_closed(self, tmp_path, monkeypatch):
        monkeypatch.setenv(KEY, "codex_gate")
        builder = _builder(tmp_path, "codex", "gpt-x")
        with patch.object(
            provider_registry, "resolve_codex_model", side_effect=provider_registry.CodexModelResolutionError("x"),
        ):
            hop = review_vendor.vendor_match_hop("codex_gate", builder)
        assert hop["reason"] == "model_unknown_for_same_vendor"
        assert "the reviewer model is unknown" in hop["detail"]

    @pytest.mark.parametrize("gate", ["codex_gate", "kimi_gate", "claude_gate", "glm_gate", "ci_gate"])
    def test_another_vendor_is_never_passed_over(self, tmp_path, gate):
        builder = _builder(tmp_path, "deepseek-harness", "deepseek-flash")
        assert review_vendor.vendor_match_hop(gate, builder) is None

    def test_an_unknown_builder_vendor_passes_nobody_over(self, tmp_path):
        builder = review_vendor.resolve_builder_vendor("dlv-none", data_dir=tmp_path)
        assert review_vendor.vendor_match_hop("deepseek_gate", builder) is None
        assert review_vendor.vendor_match_hop("deepseek_gate", None) is None

    def test_the_builder_record_carries_the_builder_model(self, tmp_path):
        record = _builder(tmp_path, "deepseek-harness", "default", receipt_model="deepseek-v4-pro").to_record()
        assert record["model"] == "default" and record["builder_model"] == "deepseek-v4-pro"

    def test_same_vendor_record_says_model_differs_only_for_a_same_vendor_reader(self, tmp_path, monkeypatch):
        monkeypatch.setenv("VNX_DEEPSEEK_GATE_MODEL", "deepseek-v4-pro")
        builder = _builder(tmp_path, "deepseek-harness", "deepseek-flash")
        record = builder.to_record()
        stamped = review_vendor.same_vendor_record("deepseek_gate", builder, record)
        assert stamped["rule"] == "model_differs"
        assert stamped["builder_model"] == "deepseek-flash" and stamped["reviewer_model"] == "deepseek-v4-pro"
        assert record["rule"] == "applied" and "reviewer_model" not in record
        assert review_vendor.same_vendor_record("claude_gate", builder, record) is record


# ---------------------------------------------------------------------------
# The takeover walk
# ---------------------------------------------------------------------------


class TestSameModelSetting:
    @pytest.mark.parametrize("value", ["", " "])
    def test_empty_gives_codex_its_own_hop(self, tmp_path, monkeypatch, value):
        monkeypatch.setenv(KEY, value)
        builder = _builder(tmp_path, "codex", "gpt-6-astra")
        hop = review_vendor.vendor_match_hop("codex_gate", builder)
        assert hop == {
            "gate": "codex_gate", "reason": NEVER, "status": "model_match",
            "builder_model": "gpt-6-astra", "reviewer_model": "gpt-6-astra",
            "detail": "codex_gate is a openai reviewer on gpt-6-astra and dispatch dlv-built built in this PR "
            "on codex/gpt-6-astra: openai never reviews its own build, on whatever model",
        }
        assert review_vendor.same_vendor_record("codex_gate", builder, builder.to_record())["rule"] == "applied"

    @pytest.mark.parametrize("model", [None, "", 42, "unknown", "gpt-x"])
    @pytest.mark.parametrize("value", ["codex_gate", ""])
    def test_unknown_builder_never_gets_an_exemption(self, tmp_path, monkeypatch, model, value):
        monkeypatch.setenv(KEY, value)
        builder = _builder(tmp_path, "codex", model)
        expected = "model_unknown_for_same_vendor" if value else NEVER
        assert review_vendor.vendor_match_hop("codex_gate", builder)["reason"] == expected
        assert review_vendor.same_vendor_record("codex_gate", builder, builder.to_record())["rule"] == "applied"

    @pytest.mark.parametrize("model", ["unknown", "gpt-x"])
    def test_unknown_reviewer_is_not_exempt(self, tmp_path, monkeypatch, model):
        monkeypatch.setenv(KEY, "codex_gate")
        monkeypatch.setenv("VNX_CODEX_MODEL", model)
        builder = _builder(tmp_path, "codex", "gpt-6-astra")
        assert review_vendor.vendor_match_hop("codex_gate", builder)["reason"] == "model_unknown_for_same_vendor"
        assert review_vendor.same_vendor_record("codex_gate", builder, builder.to_record())["rule"] == "applied"

    @pytest.mark.parametrize("value", ["codex_gate,typo_gate", "codex_gate,", ",", "ci_gate"])
    def test_invalid_setting_refuses_the_request(self, store, monkeypatch, value):
        monkeypatch.setenv(KEY, value)
        _builder(store["data_dir"], "codex", "gpt-6-astra")
        with pytest.raises(review_vendor.ReviewGateConfigError, match=f"{KEY}.*unknown model review gates"):
            _request(2305, ["codex_gate"], "dlv-built")
        assert not list(store["requests"].glob("*.json"))

    @pytest.mark.parametrize("source", ["default", "env", "global_config", "project_config", "override"])
    def test_precedence_and_source_are_recorded(self, tmp_path, monkeypatch, source):
        if source != "default":
            monkeypatch.setenv(KEY, "codex_gate, deepseek_gate")
        if source in ("global_config", "project_config", "override"):
            config_global.set_global(KEY, "codex_gate", actor="test", reason="r7b", approval_id="r7b")
        if source in ("project_config", "override"):
            with sqlite3.connect(tmp_path / "runtime_coordination.db") as conn:
                config_store_db.set_config(conn, "r7b", KEY, "codex_gate,claude_gate", actor="test", approval_id="r7b")
        if source == "override":
            monkeypatch.setenv(OVERRIDE, "codex_gate,glm_gate")
        expected = {"env": "deepseek_gate", "project_config": "claude_gate", "override": "glm_gate"}
        gates = {"codex_gate", *([expected[source]] if source in expected else [])} if source != "default" else set()
        assert review_vendor.same_model_gates() == (gates, source)
        builder = _builder(tmp_path, "codex", "openai/gpt-6-astra")
        if source == "default":
            assert review_vendor.vendor_match_hop("codex_gate", builder)["reason"] == NEVER
            return
        assert review_vendor.vendor_match_hop("codex_gate", builder) is None
        record = review_vendor.same_vendor_record("codex_gate", builder, builder.to_record())
        assert record["rule"] == "same_model_allowed" and record["same_model_gates_source"] == source

    def test_empty_override_wins_over_stored_exemption(self, tmp_path, monkeypatch):
        config_global.set_global(KEY, "codex_gate", actor="test", reason="r7b", approval_id="r7b")
        monkeypatch.setenv(OVERRIDE, "")
        assert review_vendor.same_model_gates() == (frozenset(), "override")

    def test_explicit_list_can_exempt_deepseek(self, tmp_path, monkeypatch):
        monkeypatch.setenv(KEY, "codex_gate, deepseek_gate")
        builder = _builder(tmp_path, "deepseek-harness", "deepseek-v4-pro")
        assert review_vendor.vendor_match_hop("deepseek_gate", builder) is None
        record = review_vendor.same_vendor_record("deepseek_gate", builder, builder.to_record())
        assert record["rule"] == "same_model_allowed" and record["same_model_gates_source"] == "env"

    def test_missing_registry_entry_is_not_an_empty_allowlist(self, monkeypatch):
        # Rebuild the dict instead of delitem: monkeypatch would re-insert KEY at the end on teardown
        # and reorder the shared registry, which flips `_canonical_flags` in the subsystems ledger.
        monkeypatch.setattr(
            config_registry, "CONFIG_REGISTRY",
            {k: v for k, v in config_registry.CONFIG_REGISTRY.items() if k != KEY},
        )
        with pytest.raises(review_vendor.ReviewGateConfigError, match=f"{KEY}.*cannot read unset"):
            review_vendor.same_model_gates()

    @pytest.mark.parametrize("source", ["project_config", "global_config"])
    def test_unreadable_config_does_not_fall_back_to_default(self, tmp_path, source):
        path = tmp_path / "runtime_coordination.db" if source == "project_config" else Path(os.environ["VNX_GLOBAL_CONFIG_FILE"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("unreadable config")
        with pytest.raises(review_vendor.ReviewGateConfigError, match=f"{KEY}.*{source}_error"):
            review_vendor.same_model_gates()

    @pytest.mark.parametrize("command", ["request", "request-and-execute"])
    def test_cli_reports_the_config_refusal(self, store, monkeypatch, capsys, command):
        import review_gate_manager

        monkeypatch.setenv(KEY, "typo_gate")
        _builder(store["data_dir"], "codex", "gpt-6-astra")
        assert review_gate_manager.main([
            command, "--pr", "2306", "--branch", "fix/r7b", "--review-stack", "codex_gate",
            "--dispatch-id", "dlv-built", "--changed-files", "scripts/lib/review_vendor.py",
        ]) == 2
        assert f"{KEY} (env): unknown model review gates ['typo_gate']" in capsys.readouterr().err
        assert not list(store["requests"].glob("*.json"))


@pytest.fixture
def store(tmp_path, monkeypatch):
    project_root = tmp_path / "project"
    data_dir = project_root / ".vnx-data"
    state_dir = data_dir / "state"
    for d in (state_dir / "review_gates" / "requests", state_dir / "review_gates" / "results",
              data_dir / "unified_reports"):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("VNX_HOME", str(VNX_ROOT))
    monkeypatch.setenv("PROJECT_ROOT", str(project_root))
    monkeypatch.setenv("VNX_DATA_DIR", str(data_dir))
    monkeypatch.setenv("VNX_DATA_DIR_EXPLICIT", "1")
    monkeypatch.setenv("VNX_STATE_DIR", str(state_dir))
    monkeypatch.setenv("VNX_REPORTS_DIR", str(data_dir / "unified_reports"))
    monkeypatch.setenv("VNX_DISPATCH_DIR", str(data_dir / "dispatches"))
    for key in ("VNX_REVIEW_GATE_TAKEOVER_CHAIN", "VNX_OVERRIDE_REVIEW_GATE_TAKEOVER_CHAIN"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(project_root)
    return {"data_dir": data_dir, "requests": state_dir / "review_gates" / "requests",
            "results": state_dir / "review_gates" / "results"}


def _request(pr: int, stack: list, dispatch_id: str, branch: str = "fix/r7b") -> dict:
    import review_gate_manager as rgm

    with patch("governance_receipts.emit_governance_receipt"), \
            patch.object(rgm.ReviewGateManager, "_codex_headless_available", return_value=True):
        return rgm.ReviewGateManager().request_reviews(
            pr_number=pr, branch=branch, review_stack=stack, risk_class="medium",
            changed_files=["scripts/lib/gate_request_handler.py"], mode="per_pr",
            dispatch_id=dispatch_id,
        )


class TestCodexNeverReadsACodexBuild:
    """Programme decision 309, point 4: on no model and in no round."""

    @pytest.mark.parametrize("model,by_hand", [
        ("gpt-6-astra", "same_model_allowed"), ("gpt-5.5", "model_differs"), ("gpt-x", None)])
    def test_only_the_setting_by_hand_lets_codex_through(self, tmp_path, monkeypatch, model, by_hand):
        builder = _builder(tmp_path, "codex", model)
        hop = review_vendor.vendor_match_hop("codex_gate", builder)
        assert hop["reason"] == NEVER and f"codex/{model}" in hop["detail"] and "on gpt-6-astra" in hop["detail"]
        assert review_vendor.same_vendor_record("codex_gate", builder, builder.to_record())["rule"] == "applied"
        monkeypatch.setenv(KEY, "codex_gate")
        hop = review_vendor.vendor_match_hop("codex_gate", builder)
        record = review_vendor.same_vendor_record("codex_gate", builder, builder.to_record())
        seen = (hop and hop["reason"], record["rule"], record.get("same_model_gates_source"))
        assert seen == ((None, by_hand, "env") if by_hand else ("model_unknown_for_same_vendor", "applied", None))

    @pytest.fixture
    def rounds(self, store, monkeypatch):
        reads = []

        def run(pr, providers, commits=True, branch="fix/r7b", stack=None, broken=False):
            ids = [f"dlv-pr{f'-r{n}' if n > 1 else ''}" for n in range(1, len(providers) + 1)]
            for did, provider in zip(ids, providers):
                if provider:
                    _builder(store["data_dir"], provider, "gpt-5.5" if provider == "codex" else "opus", did)
            if broken:
                (store["data_dir"] / "dispatches" / "active" / ids[0] / "dispatch-spec.json").write_text("{torn")
            messages = [f"fix: round\n\nWhy.\n\nDispatch-ID: {did}\n" for did in ids] if commits else None
            if commits == 100:
                messages = (messages * 100)[:100]
            monkeypatch.setattr("gate_request_handler.get_pr_commit_messages",
                                lambda n: reads.append(n) or messages, raising=False)
            return _request(pr, stack, ids[-1], branch)["requested"]

        return run, reads

    @pytest.mark.parametrize("providers,by", [
        (["codex", "claude"], "dlv-pr"), (["claude", "codex", "claude"], "dlv-pr-r2")])
    def test_a_later_round_by_claude_does_not_bring_codex_back(self, store, rounds, providers, by):
        run, reads = rounds
        seat, *others = run(2400, providers)
        assert (seat["seat"], seat["gate"], seat["takeover_reason"]) == ("codex_gate", "deepseek_gate", NEVER)
        assert by in seat["takeover_path"][0]["detail"] and "codex_gate" not in [s["gate"] for s in others]
        record = seat["builder_vendor"]
        assert (record["dispatch_id"], record["vendor"]) == (f"dlv-pr-r{len(providers)}", "anthropic")
        assert record["pr_builders"]["commits"] == "read"
        assert record["pr_builders"]["never_reviews_itself"] == [
            {"dispatch_id": by, "vendor": "openai", "builder_model": "gpt-5.5"}]
        assert not (store["requests"] / "pr-2400-codex_gate.json").exists()
        assert reads == [2400]  # one read for the whole request

    def test_claude_in_every_round_keeps_codex_and_names_an_unknown_dispatch(self, rounds):
        seat = rounds[0](2401, ["claude", None, "claude"])[0]
        assert seat["gate"] == seat["seat"] == "codex_gate" and "takeover_reason" not in seat
        seen = seat["builder_vendor"]["pr_builders"]
        assert seen["never_reviews_itself"] == [] and list(seen["skipped"]) == ["dlv-pr-r2"]

    UNREAD = [({"commits": False}, "commits of the PR were not read"),
              ({"commits": 100}, "first 100 commits"),
              ({"broken": True}, "spec of dispatch dlv-pr was not read")]

    @pytest.mark.parametrize("unread,said", UNREAD)
    def test_an_incomplete_history_passes_codex_over(self, store, rounds, unread, said):
        seat, *others = rounds[0](2402, ["claude", "claude"], **unread)
        assert (seat["seat"], seat["gate"], seat.get("takeover_reason")) == (
            "codex_gate", "deepseek_gate", "pr_builders_unknown")
        assert said in seat["takeover_path"][0]["detail"] and "codex_gate" not in [s["gate"] for s in others]
        assert not (store["requests"] / "pr-2402-codex_gate.json").exists()

    @pytest.mark.parametrize("unread,said", UNREAD)
    def test_the_setting_by_hand_keeps_codex_on_an_incomplete_history(self, rounds, monkeypatch, unread, said):
        monkeypatch.setenv(KEY, "codex_gate")
        seat = rounds[0](2405, ["claude", "claude"], **unread)[0]
        assert seat["gate"] == "codex_gate" and seat["builder_vendor"]["same_model_gates_source"] == "env"

    @pytest.mark.parametrize("branch", ["dispatch/dlv-pr", "dispatch/dlv-p"])
    def test_a_known_codex_build_keeps_the_stronger_reason(self, rounds, branch):
        providers = ["codex", "claude"] if branch == "dispatch/dlv-pr" else ["claude", "codex"]
        seat = rounds[0](2406, providers, commits=False, branch=branch)[0]
        assert seat["takeover_reason"] == NEVER and seat["builder_vendor"]["pr_builders"]["commits"] == "not_read"

    def test_a_listed_codex_names_the_earlier_build_it_reads(self, rounds, monkeypatch):
        monkeypatch.setenv(KEY, "codex_gate")
        record = rounds[0](2407, ["codex", "claude"])[0]["builder_vendor"]
        assert record["builder_model"] == "opus"
        assert record["decided_by"] == {"dispatch_id": "dlv-pr", "builder_model": "gpt-5.5"}

    @pytest.mark.parametrize("answers,calls,read", [
        ([(1, ""), (0, '{"commits": [{"messageBody": "b"}]}')], 2, True),
        ([(1, ""), (1, "")], 2, False),
        ([(0, "")], 1, False), ([(0, '{"commits": []}')], 1, False), ([(0, "{torn")], 1, False)])
    def test_only_a_failed_commit_read_is_tried_once_more(self, monkeypatch, answers, calls, read):
        seen = []

        def fake_run(argv, **kwargs):
            seen.append(kwargs["timeout"])
            code, out = answers[len(seen) - 1]
            return subprocess.CompletedProcess(argv, code, stdout=out, stderr="")

        monkeypatch.setattr(gate_recorder, "_gh_pr_view_json", REAL_GH_VIEW)
        monkeypatch.setattr(gate_recorder.shutil, "which", lambda _name: "gh")
        monkeypatch.setattr(gate_recorder.subprocess, "run", fake_run)
        assert (gate_recorder.get_pr_commit_messages(7) is not None, seen) == (read, [10] * calls)

    def test_with_only_codex_left_the_seat_ends_unfilled(self, store, rounds, monkeypatch):
        monkeypatch.setenv("VNX_REVIEW_GATE_TAKEOVER_CHAIN", "codex_gate")
        seat, = rounds[0](2403, ["codex", "claude"], stack=["codex_gate"])
        assert seat["status"] == "chain_exhausted" and seat["takeover_path"][0]["reason"] == NEVER
        assert not (store["requests"] / "pr-2403-codex_gate.json").exists()
        seat, = rounds[0](2408, ["claude"], commits=False, stack=["codex_gate"])
        assert seat["status"] == "chain_exhausted" and seat["takeover_path"][0]["reason"] == "pr_builders_unknown"

    def test_a_seat_that_moves_on_reads_the_commits_from_its_record(self, rounds):
        import review_gate_manager as rgm

        run, reads = rounds
        seat = run(2404, ["codex", "claude"])[0]
        builder = rgm.ReviewGateManager()._builder_vendor("dlv-pr-r2", 2404, "fix/r7b", seat["builder_vendor"])
        assert review_vendor.vendor_match_hop("codex_gate", builder)["reason"] == NEVER and reads == [2404]

    def test_a_spec_that_contradicts_itself_still_names_codex(self, tmp_path):
        builder = review_vendor.with_pr_builders(
            _builder(tmp_path, "codex", "opus"), ["dlv-built"], "read", data_dir=tmp_path)
        assert review_vendor.vendor_match_hop("codex_gate", builder)["reason"] == NEVER

    @pytest.mark.parametrize("raw", [None, "x", [], [None], [{}], [{"messageBody": None}]])
    def test_a_malformed_commit_list_is_not_read(self, monkeypatch, raw):
        monkeypatch.setattr(gate_recorder, "_gh_pr_view_json", lambda *_a: raw)
        assert gate_recorder.get_pr_commit_messages(7) is None

    def test_gh_lists_a_hundred_commits_and_the_record_says_so(self, monkeypatch):
        raw = [{"messageHeadline": "fix: x", "messageBody": f"Dispatch-ID: d-{n}\r\n"} for n in range(100)]
        monkeypatch.setattr(gate_recorder, "_gh_pr_view_json", lambda *_a: raw)
        ids, commits = review_vendor.pr_dispatch_ids("", "main", gate_recorder.get_pr_commit_messages(7))
        assert commits == "first_100_only" and ids == [f"d-{n}" for n in range(100)]


class TestModelRuleInTheWalk:
    @pytest.mark.parametrize("chain", ["codex_gate,deepseek_gate,claude_gate", ""])
    def test_codex_keeps_its_seat_and_records_the_exemption(self, store, monkeypatch, chain):
        monkeypatch.setenv(KEY, "codex_gate")  # by hand; the default gives no exemption
        monkeypatch.setenv("VNX_REVIEW_GATE_TAKEOVER_CHAIN", chain)
        _builder(store["data_dir"], "codex", "gpt-6-astra")
        seat = _request(2300, None, "dlv-built")["requested"][0]
        assert seat["gate"] == seat["seat"] == "codex_gate"
        assert "takeover_reason" not in seat
        record = seat["builder_vendor"]
        assert record["rule"] == "same_model_allowed"
        assert record["builder_model"] == record["reviewer_model"] == "gpt-6-astra"
        assert record["same_model_gates_source"] == "env"
        on_disk = json.loads((store["requests"] / "pr-2300-codex_gate.json").read_text())
        assert on_disk["builder_vendor"] == record

    def test_by_default_another_vendor_reads_a_codex_build(self, store):
        _builder(store["data_dir"], "codex", "gpt-6-astra")
        seat = _request(2303, None, "dlv-built")["requested"][0]
        assert (seat["seat"], seat["gate"], seat["takeover_reason"]) == ("codex_gate", "deepseek_gate", NEVER)
        assert seat["takeover_path"][0]["builder_model"] == "gpt-6-astra" in seat["takeover_path"][0]["detail"]
        assert not (store["requests"] / "pr-2303-codex_gate.json").exists()

    def test_a_claude_build_keeps_codex_as_its_first_seat(self, store):
        _builder(store["data_dir"], "claude", "opus")
        seat = _request(2304, None, "dlv-built")["requested"][0]
        assert seat["gate"] == seat["seat"] == "codex_gate" and "takeover_reason" not in seat

    def test_without_another_vendor_a_codex_build_gets_no_reviewer(self, store, monkeypatch):
        monkeypatch.setenv("VNX_REVIEW_GATE_TAKEOVER_CHAIN", "codex_gate")
        _builder(store["data_dir"], "codex", "gpt-6-astra")
        seat, = _request(2307, ["codex_gate"], "dlv-built")["requested"]
        assert seat["status"] == "chain_exhausted" and [hop["gate"] for hop in seat["takeover_path"]] == ["codex_gate"]
        assert not (store["requests"] / "pr-2307-codex_gate.json").exists()

    def test_a_deepseek_flash_build_keeps_seat_2_on_deepseek_gate_on_v4_pro(self, store):
        pr = 2301
        _builder(store["data_dir"], "deepseek-harness", "deepseek-flash", "dlv-ds-flash")

        seat = _request(pr, None, "dlv-ds-flash")["requested"][1]

        assert seat["gate"] == "deepseek_gate"
        assert seat["seat"] == "deepseek_gate"
        assert seat["builder_vendor"]["vendor"] == "deepseek"
        assert seat["builder_vendor"]["rule"] == "model_differs"
        assert seat["builder_vendor"]["builder_model"] == "deepseek-flash"
        assert seat["builder_vendor"]["reviewer_model"] == "deepseek-v4-pro"
        on_disk = json.loads((store["requests"] / f"pr-{pr}-deepseek_gate.json").read_text(encoding="utf-8"))
        assert on_disk["builder_vendor"]["rule"] == "model_differs"
        assert on_disk["builder_vendor"]["reviewer_model"] == "deepseek-v4-pro"

    def test_a_deepseek_v4_pro_build_gives_seat_2_to_claude_gate_through_the_chain(self, store):
        pr = 2302
        _builder(store["data_dir"], "deepseek-harness", "deepseek-v4-pro", "dlv-ds-pro")

        seat = _request(pr, None, "dlv-ds-pro")["requested"][1]

        assert (seat["seat"], seat["gate"], seat["status"]) == ("deepseek_gate", "claude_gate", "requested")
        assert seat["takeover_path"][-1]["gate"] == "deepseek_gate"
        assert seat["takeover_path"][-1]["reason"] == "model_matches_builder"
        assert not (store["requests"] / f"pr-{pr}-deepseek_gate.json").exists()


@pytest.mark.parametrize("broken, said", [
    (lambda spec: spec.write_text('["claude", "opus"]', encoding="utf-8"), "is not a JSON object"),
    # a link to itself among the buckets: the search for the spec raises an OSError
    (lambda spec: (spec.parents[2] / "loop").symlink_to("loop"), "cannot scan dispatch specs"),
])
def test_a_spec_that_cannot_be_read_passes_over_the_reviewers_vendor(tmp_path, broken, said):
    builder = _builder(tmp_path, "claude", "opus")
    _builder(tmp_path, "claude", "opus", "dlv-other")
    assert review_vendor.vendor_match_hop("codex_gate", review_vendor.with_pr_builders(
        builder, ["dlv-other"], "read", data_dir=tmp_path)) is None
    broken(tmp_path / "dispatches" / "active" / "dlv-other" / "dispatch-spec.json")

    unknown = review_vendor.resolve_builder_vendor("dlv-other", data_dir=tmp_path)
    assert unknown.vendor is None and said in unknown.reason
    hop = review_vendor.vendor_match_hop("codex_gate", review_vendor.with_pr_builders(
        builder, ["dlv-other"], "read", data_dir=tmp_path))
    assert hop is not None and hop["reason"] == "pr_builders_unknown" and said in hop["detail"]
