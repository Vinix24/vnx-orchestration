"""P3a: the seat probe's budget reservation in the cost ledger, read back by the real daily ceiling."""
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))

import cost_ledger  # noqa: E402
import cost_ledger_meetpoort as meetpoort  # noqa: E402
import harness_probe_budget as probe  # noqa: E402
import paid_lane_budget as plb  # noqa: E402

MODEL, LANE, GAP = "deepseek-v4-pro", "deepseek-harness", "unavailable:no_transcript"


@pytest.fixture
def state_dir(tmp_path, monkeypatch):
    monkeypatch.setenv(plb.ENV_DAILY_BUDGET, "5.00")
    monkeypatch.delenv(plb.ENV_OVERRIDE, raising=False)
    (tmp_path / "store" / "state").mkdir(parents=True)
    return tmp_path / "store" / "state"


def _book(state_dir, ref, days_ago=30, role="builder", cost=0.0, source="provider_reported"):
    stamp = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()
    cost_ledger.record_run(cost_ledger.RunCost(
        run_id=f"vnx-dev:dispatch:{ref}:1", project_id="vnx-dev", role=role, provider=LANE, model=MODEL,
        occurred_from=stamp, occurred_to=stamp, tokens={}, usage_completeness="unknown:test",
        billing="metered", cost_usd=cost, cost_source=source,
    ), ledger_path=plb.cost_ledger_path(state_dir))


def _open_gate(state_dir):
    [_book(state_dir, f"rollout-{role}", role=role) for role in meetpoort.REQUIRED_ROLES]


def _reserve(state_dir, run="probe-1", model=MODEL):
    return probe.reserve_probe_budget(state_dir, "vnx-dev", run, model, 4096)


def _refused(state_dir, reason, **kwargs):
    with pytest.raises(cost_ledger.BudgetRefused, match=f"^{reason}"):
        _reserve(state_dir, **kwargs)


def _kept(held, *cost):  # True when the settlement wrote nothing
    return probe.settle_probe_budget(held, *cost).startswith("kept_at_bound:")


def _fail(*args, **kwargs):
    raise OSError("disk")


@pytest.mark.parametrize("rolled_out, override, reason", [
    (False, None, "budget_gate_closed:"), (True, None, "budget_gate_closed:"), (True, "1", "budget_override_"),
    (True, "0", "budget_override_"), (True, "", "budget_override_"),
])
def test_a_closed_gate_or_override_refuses_and_appends_nothing(state_dir, monkeypatch, rolled_out, override, reason):
    ledger = plb.cost_ledger_path(state_dir)
    if rolled_out:
        _open_gate(state_dir)
    if override is not None:
        monkeypatch.setenv(plb.ENV_OVERRIDE, override)
    elif rolled_out:
        _book(state_dir, "gap", days_ago=2, cost=None, source=GAP)
    before = ledger.read_text() if ledger.exists() else None
    _refused(state_dir, reason)
    assert (ledger.read_text() if ledger.exists() else None) == before


def test_the_reservation_is_the_cap_plus_one_request_and_a_filled_ceiling_refuses_other_lanes(state_dir, monkeypatch):
    _open_gate(state_dir)
    request = (1_000_000 * 1.32 + 4096 * 3.96) / 1_000_000
    monkeypatch.setenv(plb.ENV_DAILY_BUDGET, str(round(2.0 + request, 8)))
    plb.enforce_daily_budget(LANE, state_dir)
    held = _reserve(state_dir)
    assert held.cap_usd == 2.0 and held.request_usd == pytest.approx(request)
    assert held.bound_usd == pytest.approx(2.0 + request) and plb.spent_today_usd(state_dir) == held.bound_usd
    with pytest.raises(plb.PaidLaneBudgetExceededError):
        plb.enforce_daily_budget(LANE, state_dir)


def test_two_concurrent_reservations_never_both_fit(state_dir, monkeypatch):
    _open_gate(state_dir)
    monkeypatch.setenv(probe.CAP_KEY, "3")
    start = threading.Barrier(2)

    def attempt(run):
        start.wait()
        try:
            return _reserve(state_dir, run).run_id  # about $4.3 of $5
        except cost_ledger.BudgetRefused as exc:
            return str(exc).split(":")[0]

    with ThreadPoolExecutor(2) as pool:
        results = sorted(pool.map(attempt, ["a", "b"]))
    assert results[0] == "budget_exceeded" and results[1].startswith("vnx-dev:harness_probe:")


@pytest.mark.parametrize("target, name, reason", [(meetpoort, "verdict", "budget_gate_closed:"),
    (cost_ledger, "_append_record", "budget_reservation_not_in_ledger"), (None, None, "budget_run_id_taken")])
def test_a_failed_read_or_write_or_a_taken_run_id_refuses(state_dir, monkeypatch, target, name, reason):
    _open_gate(state_dir)
    if target:
        monkeypatch.setattr(target, name, _fail)
    else:
        _reserve(state_dir)
    _refused(state_dir, reason)


def test_a_bad_cost_or_supersede_leaves_the_bound_and_a_settlement_is_final(state_dir, monkeypatch):
    _open_gate(state_dir)
    held = _reserve(state_dir)
    for cost in [(), (None,), (float("nan"),), (float("inf"),), (-0.01,), ("0.01",), (True,)]:
        assert _kept(held, *cost), cost
    assert _kept(held._replace(record_id="no-such-record"), 0.01)
    with monkeypatch.context() as broken:
        broken.setattr(cost_ledger, "_read_under_the_lock", _fail)
        assert probe.settle_probe_budget(held, 0.01) == "kept_at_bound:disk"
    waiting = cost_ledger.spool_file_for(cost_ledger.spool_dir_for(held.ledger_path), held.run_id)
    waiting.parent.mkdir()
    waiting.write_text("[]")
    assert _kept(held, 0.0)
    waiting.unlink()
    assert plb.spent_today_usd(state_dir) == held.bound_usd
    assert probe.settle_probe_budget(held, 0.05) == "settled"
    assert _kept(held, 0.0)
    # After the probe exits: the real consumer, with the gate still passed and then closed.
    monkeypatch.setenv(plb.ENV_DAILY_BUDGET, "0.05")
    with pytest.raises(plb.PaidLaneBudgetExceededError):
        plb.enforce_daily_budget(LANE, state_dir)
    # The narrowed guarantee: a gate that closes later reads receipts, which hold no probe spend.
    _book(state_dir, "late-gap", days_ago=1, cost=None, source=GAP)
    plb.enforce_daily_budget(LANE, state_dir)
    assert plb.spent_today_usd(state_dir) == 0.0


@pytest.mark.parametrize("seen, reason", [
    (None, "budget_cost_unusable"), (0.5, "budget_cost_unusable"),
    *[(bad, "budget_stream_sum_unusable") for bad in (float("nan"), float("inf"), "9", True)]])
def test_a_stream_sum_that_is_unusable_or_under_the_bound_keeps_it(state_dir, seen, reason):
    _open_gate(state_dir)
    held = _reserve(state_dir)
    assert probe.settle_probe_budget(held, None, seen).startswith(f"kept_at_bound:{reason}")
    assert plb.spent_today_usd(state_dir) == held.bound_usd


@pytest.mark.parametrize("model, output, window, versions", [
    ("deepseek-v9", 1, "real", "real"), (MODEL, 0, "real", "real"), (MODEL, None, "real", "real"),
    (MODEL, 1, None, "real"), (MODEL, 1, 0, "real"), (MODEL, 1, 1000, None), (MODEL, 1, 1000, []),
])
def test_an_unknown_model_limit_price_or_context_window_refuses(monkeypatch, model, output, window, versions):
    registry = probe.provider_registry
    if window != "real":
        section = SimpleNamespace(models={MODEL: SimpleNamespace(context_window=window)})
        monkeypatch.setattr(registry, "load", lambda *a: {"deepseek_harness": section})
        monkeypatch.setattr(registry, "resolve_model_identity", lambda *a: MODEL)
    if versions != "real":
        monkeypatch.setattr(registry, "resolve_price_versions", lambda *a: versions)
    with pytest.raises(cost_ledger.BudgetRefused, match="^budget_bound_unknown:"):
        probe.request_bound(model, output)


@pytest.mark.parametrize("value, reason", [
    *[(bad, "budget_bound_unknown:") for bad in ("", "two", "nan", "inf", "0", "-1")],
    ("1.33", "budget_cap_below_one_request:"),
])
def test_a_bad_or_too_small_cap_refuses_and_appends_nothing(state_dir, monkeypatch, value, reason):
    _open_gate(state_dir)
    before = plb.cost_ledger_path(state_dir).read_text()
    monkeypatch.setenv(probe.CAP_KEY, value)
    _refused(state_dir, reason)
    assert plb.cost_ledger_path(state_dir).read_text() == before


def test_an_unreadable_config_store_refuses_and_never_takes_the_default(state_dir):
    _open_gate(state_dir)
    (state_dir / "runtime_coordination.db").write_text("not a database")
    _refused(state_dir, "budget_bound_unknown:")
