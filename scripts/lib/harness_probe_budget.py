"""The seat probe's side of its budget reservation (bouwer-sandbox P3a).

The run stops on the cap ``VNX_HARNESS_PROBE_CAP_USD``, judged on the usage the stream reports. The
ledger holds the cap plus one request (``request_bound``), for the one that can start before the kill.
A reader that lags more than one request is corrected at settlement, not prevented.
"""

from __future__ import annotations

import logging
import math
from collections import namedtuple
from pathlib import Path
from typing import Optional, Tuple

import config_registry
import config_store_db
import cost_ledger
import paid_lane_budget
import provider_costs
from providers import provider_registry

PROVIDER = "deepseek-harness"
CAP_KEY = "VNX_HARNESS_PROBE_CAP_USD"
Reservation = namedtuple("Reservation", "run_id record_id bound_usd ledger_path request_usd cap_usd")


def request_bound(model: str, max_output_tokens: int) -> Tuple[float, str]:
    """``(one request's bound in USD, price version)`` at the latest version's highest rates; anything unknown refuses."""
    try:
        section = provider_costs.registry_key_for_provider(PROVIDER)
        key = provider_registry.resolve_model_identity(section, model)
        window = provider_registry.load()[section].models[key].context_window
        price = provider_registry.resolve_price_versions(section, key)[-1]
        limits = (max_output_tokens, window)
        p_in, p_out = max(price.input_per_mtok, price.cache_write_per_mtok or 0.0), price.output_per_mtok
        if not (all(type(n) is int and n > 0 for n in limits) and all(0 < r < math.inf for r in (p_in, p_out))):
            raise ValueError(f"output, window are {limits}; rates are {p_in!r}, {p_out!r}")
    except Exception as exc:
        raise cost_ledger.BudgetRefused(f"budget_bound_unknown: {model!r}: {exc}") from exc
    usd = (window * p_in + max_output_tokens * p_out) / 1_000_000
    return math.ceil(usd * 1e8) / 1e8, price.date or "undated"


def probe_cap_usd(state_dir: Path, project_id: str) -> float:
    """The project's spend cap. An unreadable layer or a value that is not positive and finite refuses."""
    try:
        resolver = config_store_db.make_db_resolver(lambda _: state_dir, raise_on_error=True)
        raw, source = config_registry.resolve_with_source(
            CAP_KEY, project_id, resolver, use_default_resolver=False, strict_resolver=True)
        cap = float(raw)  # an unreadable layer gives None, which raises here
        if not 0 < cap < math.inf:
            raise ValueError(f"{source} value {raw!r} is not a positive finite number")
    except Exception as exc:
        raise cost_ledger.BudgetRefused(f"budget_bound_unknown: {CAP_KEY}: {exc}") from exc
    return cap


def reserve_probe_budget(state_dir: Path, project_id: str, probe_run_id: str, model: str,
                         max_output_tokens: int) -> Reservation:
    """Reserve in the ledger the ceiling of ``state_dir`` reads; if this raises, the probe does not start."""
    request_usd, version = request_bound(model, max_output_tokens)
    cap = probe_cap_usd(state_dir, project_id)
    if cap < request_usd:
        raise cost_ledger.BudgetRefused(
            f"budget_cap_below_one_request: {CAP_KEY} {cap} < one request's bound {request_usd}")
    ledger = paid_lane_budget.cost_ledger_path(state_dir)
    line = cost_ledger.reserve_run(
        cost_ledger.run_id_for(project_id, "harness_probe", probe_run_id, 1), provider=PROVIDER,
        model=model, bound_usd=cap + request_usd, price_version=version, ledger_path=ledger,
    )
    return Reservation(line["run_id"], line["record_id"], cap + request_usd, ledger, request_usd, cap)


def settle_probe_budget(held: Reservation, cost_usd: Optional[float] = None,
                        seen_usd: Optional[float] = None) -> str:
    """``settled``, ``settlement_spooled`` (booked at the next replay) or ``kept_at_bound:<why>``.

    Without a ``cost_usd``, ``seen_usd`` (the stream's priced sum) is booked if it exceeds the bound.
    """
    if cost_usd is None and seen_usd is not None:
        if type(seen_usd) not in (int, float) or not math.isfinite(seen_usd):
            why = f"budget_stream_sum_unusable: {seen_usd!r}"
            logging.getLogger(__name__).warning("probe budget %s stays at the bound: %s", held.run_id, why)
            return f"kept_at_bound:{why}"
        if seen_usd > held.bound_usd:
            cost_usd = seen_usd
    try:
        written = cost_ledger.settle_run(held.run_id, held.record_id, cost_usd, ledger_path=held.ledger_path)
    except (cost_ledger.CostLedgerRefusal, OSError) as exc:
        logging.getLogger(__name__).warning("probe budget %s stays at the bound: %s", held.run_id, exc)
        return f"kept_at_bound:{exc}"
    return "settled" if written.landed == "ledger" else "settlement_spooled"
