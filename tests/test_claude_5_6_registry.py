"""Opus 5.6 and Sonnet 5.6 in the registry, dated prices, and unknown cost for an unregistered model."""
from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

import pytest

SCRIPTS_LIB = Path(__file__).resolve().parent.parent / "scripts" / "lib"
sys.path.insert(0, str(SCRIPTS_LIB))

import cost_ledger
import provider_costs
from cost_loader import compute_cost_per_call
from providers import model_normalizer, provider_registry

ENTRIES = {
    "sonnet-5-6": ("claude-sonnet-5-6", 2.00, 10.00, 0.10),
    "opus-5-6": ("claude-opus-5-6", 4.00, 20.00, 0.20),
}


@pytest.mark.parametrize("key", sorted(ENTRIES))
def test_5_6_entry_has_price_context_and_source(key):
    model_id, price_in, price_out, cache = ENTRIES[key]
    entry = provider_registry.load()["anthropic"].models[key]
    assert entry.litellm_name == f"anthropic/{model_id}"
    assert (entry.cost_input_per_mtok, entry.cost_output_per_mtok, entry.cost_cache_read_per_mtok) == (
        price_in, price_out, cache)
    assert (entry.max_tokens, entry.context_window) == (128000, 1000000)
    assert entry.price_checked_at == "2026-12-21"
    assert "platform.claude.com/docs/en/about-claude/pricing" in entry.price_source
    assert [version.date for version in entry.price_versions] == ["2026-12-21"]


def test_sonnet_alias_resolves_to_5_6():
    entry = provider_registry.load()["anthropic"].models["sonnet"]
    assert entry.litellm_name == "anthropic/claude-sonnet-5-6"
    assert entry.cost_cache_read_per_mtok == 0.10
    assert model_normalizer.comparable_model_name("sonnet") == "sonnet-5-6"
    assert model_normalizer.comparable_model_name("claude-sonnet-5-6") == "sonnet-5-6"
    assert model_normalizer.comparable_model_name("claude-sonnet-5-5") == "sonnet-5-5"


@pytest.mark.parametrize("family", ["sonnet", "opus"])
def test_normalizer_keeps_5_5_5_and_5_6_apart(family):
    keys = [f"{family}-5", f"{family}-5-5", f"{family}-5-6"]
    for prefix in ("claude-", "anthropic/claude-"):
        assert [model_normalizer.normalize_model_name(prefix + key) for key in keys] == keys
    assert len({model_normalizer.comparable_model_name("claude-" + key) for key in keys}) == 3


@pytest.mark.parametrize("key", sorted(ENTRIES))
def test_cost_loader_prices_both_5_6_ids(key):
    model_id, price_in, price_out, _ = ENTRIES[key]
    assert compute_cost_per_call(model_id) == pytest.approx((5000 * price_in + 2000 * price_out) / 1_000_000)


@pytest.mark.parametrize("moment, cost, version", [
    ("2026-10-01T12:00:00Z", 0.20, "2026-09-29"),
    ("2026-12-20T23:59:59Z", 0.20, "2026-09-29"),
    ("2026-12-21T00:00:00Z", 0.10, "2026-12-21"),
    ("2026-09-01T00:00:00Z", 0.20, "2026-09-29"),
    (None, 0.10, "2026-12-21"),
])
@pytest.mark.parametrize("field", ["ts", "priced_at"])
def test_sonnet_5_5_run_is_priced_by_its_date(field, moment, cost, version):
    segment = {"cache_read": 1_000_000, **({field: moment} if moment else {})}
    assert provider_costs.price_run("claude", "claude-sonnet-5-5", [segment]) == (
        cost, f"claude-sonnet-5-5@{version}")


def test_unreadable_run_date_is_not_priced_as_latest():
    with pytest.raises(ValueError):
        provider_costs.price_run("claude", "sonnet-5-5", [{"input": 1, "ts": "not-a-date"}])


@pytest.mark.parametrize("occurred, cost", [("2026-10-01T12:00:00Z", 0.20), ("2026-12-22T12:00:00Z", 0.10)])
def test_ledger_record_keeps_the_price_of_the_run_date(occurred, cost):
    usage = dict.fromkeys(cost_ledger.TOKEN_FIELDS, 0)
    usage["cache_hit"] = 1_000_000
    record = cost_ledger.build_record(cost_ledger.RunCost(
        run_id="proj-a:provider_dispatch:d-1:1", project_id="proj-a", role="builder", provider="claude",
        model="claude-sonnet-5-5", billing="subscription", occurred_from=occurred, occurred_to=occurred,
        usage_completeness="complete", **{"tokens": usage},
    ))
    assert record["api_equivalent_usd"] == pytest.approx(cost)


@pytest.mark.parametrize("model", ["claude-sonnet-9-9", "claude-opus-5-9", "sonnet-5-7"])
def test_unregistered_model_has_unknown_cost_and_one_warning(model, caplog):
    with caplog.at_level(logging.WARNING):
        result = provider_costs.price_run("claude", model, [{"input": 1000, "output": 1000}])
    assert result == (None, f"unavailable:no_price:{model}")
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1 and model in warnings[0].getMessage()


def test_dated_snapshot_of_a_registered_model_is_still_priced():
    cost, _ = provider_costs.price_run("claude", "claude-sonnet-5-6-20261221", [{"input": 1_000_000}])
    assert cost == 2.00


def test_unregistered_model_is_booked_null_never_zero(monkeypatch):
    written = []
    monkeypatch.setattr(provider_costs, "append_cost_event", lambda event, path: written.append(event))
    monkeypatch.setattr(provider_costs, "record_project_id_refusal", lambda *args: None)
    cost, source = provider_costs.price_run("claude", "claude-sonnet-9-9", [{"input": 10}])
    provider_costs.emit_provider_cost("claude", "claude-sonnet-9-9", 10, 0, cost, cost_source=source)
    line = json.loads(json.dumps(written[0]))
    assert line["cost_usd_estimate"] is None
    assert line["cost_source"] == "unavailable:no_price:claude-sonnet-9-9"
