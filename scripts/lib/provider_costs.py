#!/usr/bin/env python3
"""provider_costs.py — Central provider-cost NDJSON emitter.

ADR-005: Writes append-only NDJSON events to .vnx-data/events/provider_costs.ndjson
BEFORE any downstream state mutation.

ADR-007/094: Caller identity or a separate, unattributed ledger.

ADR-043 §6: every actor on the ledger takes the lock file
``events/provider_costs.lock`` first (:func:`ledger_lock`), and the ledger's own
``flock`` under it.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import sys
from contextlib import contextmanager
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).parent))

from project_id_refusals import data_home, record_project_id_refusal, UNATTRIBUTED_LEDGER_NAME
from vnx_ids import PROJECT_ID_RE

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Price resolution (ADR-040)
# ---------------------------------------------------------------------------
# The hardcoded _PROVIDER_RATES table is gone. Every price now comes from the
# model registry (scripts/lib/providers/wave7_models.yaml), read through
# price_run(). A model without a price returns "unavailable:no_price:<model>"
# as the cost_source — never a silent 0.

# Maps VNX provider literals to wave7_models.yaml registry section keys.
# litellm:<sub> providers are resolved separately (see price_run).
_PROVIDER_TO_REGISTRY_KEY: dict[str, str] = {
    "claude": "anthropic",
    "codex": "openai",
    "gemini": "google",
    "kimi": "kimi_cli",
    "deepseek-harness": "deepseek_harness",
    "glm-harness": "zai",
    "local-gemma": "local_gemma",
}

# Provider literals billed as a flat subscription/OAuth lane rather than per
# token. This is a LANE property (kimi CLI OAuth, local ollama), not a price —
# it exists so emit_provider_cost can still label the billing_mode after the
# rate table was removed. Everything metered goes through price_run.
_SUBSCRIPTION_FLAT_PROVIDERS = frozenset({"kimi", "litellm:moonshot", "litellm:ollama"})

# The billing modes a provider cost event can carry (emit_provider_cost).
BILLING_MODES = frozenset({"metered", "subscription", "unmetered"})


def registry_key_for_provider(provider: str) -> str | None:
    """The wave7_models.yaml section a VNX provider literal is priced and identified in.

    ``litellm:<sub>[:...]`` resolves to ``<sub>``. ``None`` when the provider has
    no section: the caller reports it, it never guesses one.
    """
    registry_key = _PROVIDER_TO_REGISTRY_KEY.get(provider)
    if registry_key is None and provider.startswith("litellm:") and ":" in provider:
        registry_key = provider.split(":", 1)[1].split(":", 1)[0]
    return registry_key or None


def _as_utc(ts: object) -> datetime:
    """A timestamp as a datetime, in UTC when it carries a zone. An unreadable one raises ValueError."""
    dt = ts if isinstance(ts, datetime) else datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    return dt.astimezone(timezone.utc) if dt.tzinfo is not None else dt


def _registered_versions(provider: str, model: str) -> list | None:
    """The price versions of a registered ``model``; ``None``, with one warning naming it, otherwise.

    Identity is strict (``resolve_model_identity``): an unregistered id such as
    ``claude-sonnet-9-9`` never takes the price of the family key it starts with.
    """
    from providers import provider_registry  # noqa: PLC0415 — lazy, cycle-safe

    registry_key = registry_key_for_provider(provider)
    versions = None
    if registry_key:
        try:
            key = provider_registry.resolve_model_identity(registry_key, model)
            versions = provider_registry.resolve_price_versions(registry_key, key)
        except provider_registry.RegistryLookupError:  # vnx-silent-except: warned below, cost stays unknown
            versions = None
    if not versions:
        logger.warning(
            "price_run: no registered price for model %r (provider %r); cost is unknown", model, provider,
        )
    return versions


def _version_for(versions: list, segment: dict):
    """The price version in force when the segment ran (ADR-040).

    The segment's ``ts``, else its ``priced_at``; a segment with neither is a run
    priced now and takes the latest. A run older than the first version takes the
    first, the oldest price the registry knows.
    """
    moment = segment.get("ts") or segment.get("priced_at")
    if moment is None:
        return versions[-1]
    day = _as_utc(moment).date().isoformat()
    in_force = [version for version in versions if version.date <= day]
    return in_force[-1] if in_force else versions[0]


def _segment_cost(version, segment: dict) -> float:
    """USD for one segment at ``version``'s rates, off-peak when the version has that split."""
    has_split = (
        version.off_peak_input_per_mtok is not None
        and version.off_peak_output_per_mtok is not None
    )
    off_peak = has_split and not _segment_is_peak(segment, has_split)
    in_rate = version.off_peak_input_per_mtok if off_peak else version.input_per_mtok
    out_rate = version.off_peak_output_per_mtok if off_peak else version.output_per_mtok
    cost = (int(segment.get("input") or 0) / 1_000_000) * in_rate
    cost += (int(segment.get("output") or 0) / 1_000_000) * out_rate
    if version.cache_read_per_mtok:
        cost += (int(segment.get("cache_read") or 0) / 1_000_000) * version.cache_read_per_mtok
    if version.cache_write_per_mtok:
        cost += (int(segment.get("cache_write") or 0) / 1_000_000) * version.cache_write_per_mtok
    return cost


# DeepSeek's peak windows on a weekday, as ``[from, until)`` UTC hours (ADR-040).
_PEAK_WINDOWS_UTC = ((1, 4), (6, 10))


def window_is_off_peak(start: object, end: object) -> bool:
    """True only when no instant from ``start`` through ``end`` lies in a peak window.

    A start or end that is missing or has no zone, and an end before the start,
    prove nothing: the answer is False, so the run is priced at the peak rate.
    """
    if not all(isinstance(moment, datetime) and moment.utcoffset() is not None for moment in (start, end)):
        return False
    first, last = _as_utc(start), _as_utc(end)
    if last < first:
        return False
    day = first.date()
    while day <= last.date():
        if day.weekday() < 5:
            for opens, closes in _PEAK_WINDOWS_UTC:
                if (first < datetime.combine(day, time(closes), timezone.utc)
                        and last >= datetime.combine(day, time(opens), timezone.utc)):
                    return False
        day += timedelta(days=1)
    return True


def _is_peak(ts: object) -> bool:
    """Classify a timestamp against the DeepSeek peak window (ADR-040).

    Peak is 01:00-04:00 and 06:00-10:00 UTC on weekdays; off-peak (dal) is the
    rest and bills at half the peak rate. A weekend or an out-of-window weekday
    hour is off-peak.
    """
    dt = _as_utc(ts)
    if dt.weekday() >= 5:  # Saturday / Sunday
        return False
    hour = dt.hour + dt.minute / 60.0 + dt.second / 3600.0
    return any(opens <= hour < closes for opens, closes in _PEAK_WINDOWS_UTC)


def _segment_is_peak(segment: dict, has_split: bool) -> bool:
    """Decide whether a segment bills at the peak or off-peak rate.

    ``has_split`` is whether the resolved price version carries an off-peak
    split at all. When it does, the segment's explicit ``peak`` flag wins, then
    its ``ts`` timestamp (classified via :func:`_is_peak`), then the peak
    default — the upper bound, never an under-report.
    """
    if not has_split:
        return True
    if "peak" in segment:
        return bool(segment["peak"])
    ts = segment.get("ts")
    if ts is not None:
        return _is_peak(ts)
    return True


def price_run(provider: str, model: str, segments) -> tuple[float | None, str]:
    """Price one run, split into segments at a price boundary (ADR-040).

    The single entry point for pricing. Resolves ``(provider, model)`` against
    the model registry and applies per segment the dated price version in force
    at its ``ts`` or ``priced_at`` (the latest without one), so a run that crosses a price boundary (DeepSeek's peak window) is priced
    with two rates.

    Args:
        provider: VNX provider literal (``"claude"``, ``"codex"``, ``"gemini"``,
            ``"kimi"``, ``"deepseek-harness"``, ``"glm-harness"``,
            ``"local-gemma"``) or a litellm sub-provider (``"litellm:deepseek"``,
            ``"litellm:zai"``, ``"litellm:moonshot"``).
        model: model name as carried by the caller (bare registry key,
            provider-prefixed slug, or slash-qualified litellm name).
        segments: iterable of segment mappings. Each segment carries token
            counts — ``input``, ``output``, ``cache_read``, ``cache_write``
            (all optional, default 0) — and optionally a rate-class selector
            ``peak`` (bool) or ``ts`` (datetime / ISO-8601) for providers with
            a peak/off-peak split. A segment with neither defaults to peak.
            ``priced_at`` dates a segment without setting its rate class.

    Returns:
        ``(cost_usd, cost_source)``. ``cost_usd`` is the total USD cost, or
        ``None`` when the model is not registered or has no price
        (one warning names it). ``cost_source`` is a provenance
        string: ``"<model>@<version-date>"`` for a priced run, or
        ``"unavailable:no_price:<model>"`` for a model without a price — never
        a silent 0.
    """
    versions = _registered_versions(provider, model)
    if not versions:
        return None, f"unavailable:no_price:{model}"

    total, applied = 0.0, []
    for segment in segments or []:
        if not isinstance(segment, dict):
            continue
        version = _version_for(versions, segment)
        applied.append(version.date)
        total += _segment_cost(version, segment)

    return round(total, 8), f"{model}@{max(applied, default=versions[-1].date)}"


def _make_record_id(
    dispatch_id: str | None,
    timestamp: str,
    project_id: str = "",
    event_type: str = "",
    input_tokens: int | None = None,
    output_tokens: int | None = None,
) -> str:
    """Stable idempotency key: sha256[:32] of all discriminating fields.

    Includes token counts so two emits in the same second remain distinct.
    Includes project_id per ADR-007.
    """
    raw = (
        f"{dispatch_id or ''}:{project_id}:{event_type}:{timestamp}"
        f":{input_tokens or 0}:{output_tokens or 0}"
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def cost_project_id(value: object) -> Optional[str]:
    """A caller's valid id, excluding symlinked tenant stores; None means unattributed."""
    if isinstance(value, str) and PROJECT_ID_RE.fullmatch(value):
        if not (data_home() / value).is_symlink():
            return value
    return None


def _resolve_costs_path() -> Path:
    """Resolve an explicit store, otherwise the machine-wide unattributed ledger.

    ``caller_costs_path`` supplies caller identity when no store is pinned. ``VNX_DATA_DIR`` is
    honored ONLY together with ``VNX_DATA_DIR_EXPLICIT=1`` (OI-126 two-key
    contract).

    NEVER derive this from the module's own location: in a central install
    ``__file__`` sits inside the read-only ``~/.vnx-system/versions/<v>/`` tree,
    so ``resolve_data_dir(__file__)`` resolved the keystone and the mkdir in
    ``emit_provider_cost`` died with EACCES on EVERY provider lane — the
    2026-07-31 fleet-wide plan-gate block.
    """
    explicit_flag = os.environ.get("VNX_DATA_DIR_EXPLICIT") == "1"
    explicit_val = os.environ.get("VNX_DATA_DIR", "")
    if explicit_flag and explicit_val:
        data_dir = Path(explicit_val).resolve()
    else:
        return data_home() / UNATTRIBUTED_LEDGER_NAME
    return costs_path_in(data_dir)


def caller_costs_path(project_id: object) -> Path:
    """Keep the existing store override; otherwise use only the caller's validated id."""
    unattributed = data_home() / UNATTRIBUTED_LEDGER_NAME
    if cost_project_id(project_id) is None:
        return unattributed
    path = _resolve_costs_path()
    return costs_path_in(data_home() / project_id) if path == unattributed else path


def costs_path_in(data_dir: Path) -> Path:
    """The cost ledger of the store ``data_dir``: ``<data_dir>/events/provider_costs.ndjson``."""
    return Path(data_dir) / "events" / "provider_costs.ndjson"


def ledger_lock_path(costs_path: Path) -> Path:
    """``provider_costs.lock`` next to the ledger: the lock file of ADR-043 §6."""
    return Path(costs_path).with_suffix(".lock")


@contextmanager
def ledger_lock(costs_path: Path, operation: int):
    """Hold the ledger's lock file, the lock every actor on the ledger takes first (ADR-043 §6).

    ``operation`` is ``fcntl.LOCK_EX`` for a writer and ``fcntl.LOCK_SH`` for a
    reader. The file is created with ``O_CREAT`` and never removed: a removed
    lock file lets two actors lock two different files. The ledger's own
    ``flock`` is taken under this one, never the other way round. The open or
    the lock raises its ``OSError``, and nothing is held then.
    """
    lock_path = ledger_lock_path(costs_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_RDONLY | os.O_CREAT | os.O_CLOEXEC, 0o644)
    try:
        fcntl.flock(fd, operation)
        yield
    finally:
        os.close(fd)


def emit_provider_cost(
    provider: str,
    model: str,
    input_tokens: int | None,
    output_tokens: int | None,
    cost_usd_estimate: float | None,
    dispatch_id: str | None = None,
    project_id: str = "",
    metadata: dict | None = None,
    cost_source: str | None = None,
    billing_mode: str | None = None,
) -> None:
    """Append a provider cost NDJSON event to .vnx-data/events/provider_costs.ndjson.

    ADR-005: written before any downstream state mutation.
    ADR-007/094: caller project_id, or a separate unattributed event.
    ADR-043 §6: appended under the lock file (:func:`ledger_lock`, exclusive),
    then under the ledger's own ``flock``, the order of every ledger actor.

    Attributed write failures raise; unattributed failures log ERROR.

    Tenant resolution (best-effort, NOT fail-closed): the cost log is an
    append-only NDJSON receipt, not a central-DB table, so the ADR-007
    DEFAULT-ban does not bind it and it must NEVER skip an event (cost-audit =
    no data-loss). Callers that hold a store ``db_path`` (provider_dispatch,
    recovery) pass a store-derived pid explicitly; absent that, the event goes
    to the machine-wide unattributed ledger (ADR-094), never an env tenant.

    ``cost_source`` carries the price provenance from ``price_run`` (``<model>@
    <version-date>`` or ``unavailable:no_price:<model>``), so a missing price
    is never recorded as a free run — ``cost_usd_estimate`` stays ``None`` and
    the source names why.

    ``billing_mode`` is the caller's own statement of how the call is billed,
    one of :data:`BILLING_MODES`; it replaces the derivation below. A run on a
    subscription costs 0 at the margin, and a ``cost_usd_estimate`` of 0.0
    would otherwise be booked ``metered`` (claude_gate, R7). Any other value
    raises ValueError before anything is written.
    """
    if billing_mode is not None and billing_mode not in BILLING_MODES:
        raise ValueError(
            f"billing_mode {billing_mode!r} is not one of {', '.join(sorted(BILLING_MODES))}"
        )
    effective_project_id = cost_project_id(project_id)
    timestamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    record_id = _make_record_id(
        dispatch_id,
        timestamp,
        project_id=effective_project_id,
        event_type="provider_cost",
        input_tokens=input_tokens,
        output_tokens=output_tokens,
    )

    # Determine billing mode from cost_usd_estimate and the subscription-flat
    # lane set (the rate table that used to carry the flat flag is gone),
    # unless the caller stated it.
    if billing_mode is None:
        if cost_usd_estimate is not None:
            billing_mode = "metered"
        elif provider in _SUBSCRIPTION_FLAT_PROVIDERS:
            billing_mode = "subscription"
        else:
            billing_mode = "unmetered"

    event: dict = {
        "record_id": record_id,
        "project_id": effective_project_id,
        "provider": provider,
        "model": model,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cost_usd_estimate": cost_usd_estimate,
        "cost_source": cost_source,
        "billing_mode": billing_mode,
        "dispatch_id": dispatch_id,
        "timestamp": timestamp,
    }
    if metadata:
        event["metadata"] = metadata

    if effective_project_id is None:
        append_unattributed(event, "emit_provider_cost")
        return
    append_cost_event(event, caller_costs_path(effective_project_id))


def append_cost_event(event: dict, costs_path: Path) -> None:
    """Append strict JSON under the sidecar lock, then the ledger lock."""
    line = json.dumps(event, separators=(",", ":"), allow_nan=False) + "\n"
    with ledger_lock(costs_path, fcntl.LOCK_EX), costs_path.open("a", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            fh.write(line)
            fh.flush()
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def append_unattributed(event: dict, context: str) -> None:
    """Preserve an unassigned run; a failed write stays visible in ERROR and the record."""
    event.pop("project_id", None)
    event.update(reason="project_id_unresolved", cwd=os.getcwd())
    record_project_id_refusal(context, data_home(), "project_id_unresolved")
    try:
        append_cost_event(event, data_home() / UNATTRIBUTED_LEDGER_NAME)
    except (OSError, ValueError) as exc:  # vnx-silent-except: cost recorder must not fail the run; ERROR names the lost write
        event.update(write_error=str(exc), cost_usd=None, cost_source="unavailable:unattributed_write_failed")
        logger.error("%s: unattributed cost write failed: %s", context, exc)
