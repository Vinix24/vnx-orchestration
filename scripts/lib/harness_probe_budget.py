"""The seat probe's side of its budget reservation (bouwer-sandbox P3a).

``bound_usd = (R + 1) * (context_window * p_in + max_output * p_out)``, ``R`` the request cap.
"""

from __future__ import annotations

import logging
import math
from collections import namedtuple
from pathlib import Path
from typing import Optional, Tuple

import cost_ledger
import paid_lane_budget
import provider_costs
from providers import provider_registry

PROVIDER = "deepseek-harness"
Reservation = namedtuple("Reservation", "run_id record_id bound_usd ledger_path")


def probe_bound(model: str, max_requests: int, max_output_tokens: int) -> Tuple[float, str]:
    """``(bound_usd, price version)`` at the latest version's highest rates; anything unknown refuses."""
    try:
        section = provider_costs.registry_key_for_provider(PROVIDER)
        key = provider_registry.resolve_model_identity(section, model)
        window = provider_registry.load()[section].models[key].context_window
        price = provider_registry.resolve_price_versions(section, key)[-1]
        limits = (max_requests, max_output_tokens, window)
        p_in, p_out = max(price.input_per_mtok, price.cache_write_per_mtok or 0.0), price.output_per_mtok
        if not (all(type(n) is int and n > 0 for n in limits) and all(0 < r < math.inf for r in (p_in, p_out))):
            raise ValueError(f"requests, output, window are {limits}; rates are {p_in!r}, {p_out!r}")
    except Exception as exc:
        raise cost_ledger.BudgetRefused(f"budget_bound_unknown: {model!r}: {exc}") from exc
    usd = (max_requests + 1) * (window * p_in + max_output_tokens * p_out) / 1_000_000
    return math.ceil(usd * 1e8) / 1e8, price.date or "undated"


def reserve_probe_budget(state_dir: Path, project_id: str, probe_run_id: str, model: str,
                         max_requests: int, max_output_tokens: int) -> Reservation:
    """Reserve in the ledger the ceiling of ``state_dir`` reads; if this raises, the probe does not start."""
    bound, version = probe_bound(model, max_requests, max_output_tokens)
    ledger = paid_lane_budget.cost_ledger_path(state_dir)
    line = cost_ledger.reserve_run(
        cost_ledger.run_id_for(project_id, "harness_probe", probe_run_id, 1), provider=PROVIDER,
        model=model, bound_usd=bound, price_version=version, ledger_path=ledger,
    )
    return Reservation(line["run_id"], line["record_id"], bound, ledger)


def settle_probe_budget(held: Reservation, cost_usd: Optional[float] = None) -> str:
    """``settled``, ``settlement_spooled`` (booked at the next replay) or ``kept_at_bound:<why>``."""
    try:
        written = cost_ledger.settle_run(held.run_id, held.record_id, cost_usd, ledger_path=held.ledger_path)
    except (cost_ledger.CostLedgerRefusal, OSError) as exc:
        logging.getLogger(__name__).warning("probe budget %s stays at the bound: %s", held.run_id, exc)
        return f"kept_at_bound:{exc}"
    return "settled" if written.landed == "ledger" else "settlement_spooled"
