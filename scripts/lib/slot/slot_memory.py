"""Host-wide memory samples and the memory condition for heavy requests (RS-5).

Pure over the ADR-062 ``state`` dict (sections 4 and 11); ``take_sample`` is the one seam,
its runner injected (RS-6). Each sample is judged at its own moment with only the samples
before it, and an absent ``policy`` key (RS-2 validates it) raises ``KeyError``."""

from __future__ import annotations

import sys
import time

from process_tree_load import parse_meminfo, parse_swapusage, parse_vm_stat

BUCKET_SECONDS = 30
RETENTION_SECONDS = 600
FRESH_SECONDS = 120
GROWTH_WINDOW_SECONDS = 300
GROWTH_MIN_SPAN_SECONDS = 240
RECOVERY_BUCKETS = 2

ADMIT = "admit"
WAIT = "wait"
MEMORY_GUARD = "memory_guard"
MEMORY_METRIC_UNAVAILABLE = "memory_metric_unavailable"
MEMORY_REASONS = frozenset({MEMORY_GUARD, MEMORY_METRIC_UNAVAILABLE})
MEMORY_WAIT_EXIT = 75


def bucket_start(now: float) -> int:
    """Epoch second rounded down to its 30-second bucket."""
    return int(now) // BUCKET_SECONDS * BUCKET_SECONDS


def _number(value) -> float | None:
    """A real number, or None for anything else (null, bool, string). Never 0."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _usable(sample: dict) -> bool:
    """True only for a positively ``ok`` sample that carries both values."""
    return (sample.get("status") == "ok"
            and _number(sample.get("swap_used_mb")) is not None
            and _number(sample.get("compressor_gb")) is not None)


def _retained(sample: dict, now: float) -> bool:
    """Keep the last 600 seconds. A sample without a readable time is dropped."""
    started = _number(sample.get("bucket_start"))
    return started is not None and now - started <= RETENTION_SECONDS


def record_sample(state: dict, sample: dict, now: float) -> bool:
    """Write the sample for the bucket of ``now`` only when that bucket is empty.

    Returns whether it wrote. Samples older than ``RETENTION_SECONDS`` go (on time,
    never on count); the list stays sorted. A status other than exactly ``ok``, or
    ``ok`` without both values, is stored ``unavailable`` with nulls, never as 0.
    """
    bucket = bucket_start(now)
    samples = state.setdefault("samples", [])
    samples[:] = [s for s in samples if _retained(s, now)]
    if any(s.get("bucket_start") == bucket for s in samples):
        return False
    stamped = _number(sample.get("measured_at"))
    ok = stamped is not None and _usable(sample)
    samples.append({
        "bucket_start": bucket,
        "measured_at": int(stamped) if stamped is not None else None,
        "swap_used_mb": sample.get("swap_used_mb") if ok else None,
        "compressor_gb": sample.get("compressor_gb") if ok else None,
        "status": "ok" if ok else "unavailable",
    })
    samples.sort(key=lambda s: _number(s.get("bucket_start")) or 0)
    return True


def needs_own_sample(state: dict, now: float) -> bool:
    """True when the bucket of ``now`` is empty: the request measures itself."""
    bucket = bucket_start(now)
    return not any(s.get("bucket_start") == bucket for s in state.get("samples") or [])


def _measurement_reason(sample: dict | None, now: float) -> str | None:
    """``memory_metric_unavailable`` unless ``sample`` is usable and fresh at ``now``."""
    measured_at = _number((sample or {}).get("measured_at"))   # no sample: None, unavailable
    fresh = measured_at is not None and 0 <= now - measured_at <= FRESH_SECONDS
    return None if fresh and _usable(sample) else MEMORY_METRIC_UNAVAILABLE


def _sample_is_clean(samples: list[dict], index: int, memory: dict) -> bool:
    """Whether ``samples[index]`` (sorted on bucket) passed at its own moment.

    Judged at its ``measured_at`` with only ``samples[:index + 1]``, so no later sample or
    clock can change it; not fresh at the last second of its own bucket means it went in
    stale. Growth rule with two usable samples 4 minutes apart there, else level rule.
    """
    target = samples[index]
    moment, started = _number(target.get("measured_at")), _number(target.get("bucket_start"))
    if (moment is None or started is None
            or _measurement_reason(target, started + BUCKET_SECONDS - 1) is not None):
        return False
    window = [s for s in samples[:index + 1] if _usable(s)
              and _number(s.get("measured_at")) is not None
              and 0 <= moment - s["measured_at"] <= GROWTH_WINDOW_SECONDS]
    first = min(window, key=lambda s: s["measured_at"])   # the target itself is in the window
    growth = moment - first["measured_at"] >= GROWTH_MIN_SPAN_SECONDS
    hot = (target["swap_used_mb"] - first["swap_used_mb"] >= memory["swap_growth_mb"] if growth
           else target["swap_used_mb"] >= memory["swap_level_mb"])
    return not (hot and target["compressor_gb"] >= memory["compressor_gb"])


def memory_verdict(state: dict, policy: dict, profile: str, now: float) -> tuple[str, list[str]]:
    """``(decision, reasons)`` for one request of ``profile``, per ADR-062.

    ``heavy`` belongs to the request, so a nested lease or a top-up under a light parent
    is checked like a new one; a non-heavy profile admits and leaves ``memory_recovery``.
    ``now`` only decides whether the newest sample is stale for this request; a block lifts
    when ``_sample_is_clean`` passes the last two samples, two buckets, no stale gap between.
    """
    if not policy["profiles"][profile].get("heavy"):
        return ADMIT, []
    samples = sorted(state.get("samples") or [], key=lambda s: _number(s.get("bucket_start")) or 0)
    recovery = state.setdefault("memory_recovery", {"blocked": False, "clean_buckets": []})
    reason = _measurement_reason(samples[-1] if samples else None, now)
    run: list[dict] = []        # the clean run that ends the record, oldest first
    for index in range(len(samples) - 1, -1, -1):
        if (reason is not None or len(run) == RECOVERY_BUCKETS
                or not _sample_is_clean(samples, index, policy["memory"])
                or run and _measurement_reason(samples[index], run[0]["measured_at"]) is not None):
            break   # stale before the next was measured: no fresh sample in between either
        run.insert(0, samples[index])
    clean = [s["bucket_start"] for s in run]
    if not clean or (recovery.get("blocked") and len(clean) < RECOVERY_BUCKETS):
        recovery["blocked"], recovery["clean_buckets"] = True, clean
        return WAIT, [reason or MEMORY_GUARD]
    recovery["blocked"], recovery["clean_buckets"] = False, []
    return ADMIT, []


def memory_refusal(waited_s: float, max_wait_s: float, reasons: list[str]) -> int | None:
    """Exit 75 when memory is the only thing left after ``max_wait_s``, else None.

    ``observe`` only reports; RS-8 decides the mode. Any other waiting reason
    (capacity, queue) belongs to another component, so this returns None then.
    """
    if waited_s < max_wait_s:
        return None
    if not reasons or not set(reasons) <= MEMORY_REASONS:
        return None
    return MEMORY_WAIT_EXIT


def _read_darwin(run) -> tuple[int, int] | None:
    """``(swap used, compressor)`` bytes from ``sysctl vm.swapusage`` and ``vm_stat``."""
    swap_text = run(["sysctl", "vm.swapusage"])
    compressor_text = run(["vm_stat"])
    if not isinstance(swap_text, str) or not isinstance(compressor_text, str):
        return None
    swap, compressor = parse_swapusage(swap_text), parse_vm_stat(compressor_text)
    return None if swap is None or compressor is None else (swap, compressor)


def _read_linux(run) -> tuple[int, int] | None:
    """``(swap used, compressor)`` bytes from ``/proc/meminfo``."""
    text = run(["cat", "/proc/meminfo"])
    return parse_meminfo(text) if isinstance(text, str) else None


_READERS = {"darwin": _read_darwin, "linux": _read_linux}


def take_sample(run, now: float | None = None, platform: str | None = None) -> dict:
    """Measure swap and the compressor through ``run`` (argv -> stdout text).

    The one impure seam: RS-6 injects the runner, the platform picks the commands and
    the parsers of ``process_tree_load`` read the text. A runner that raises, text the
    parsers cannot read, or a platform without a reader gives ``status: unavailable``
    with null values — never 0.
    """
    measured_at = int(time.time() if now is None else now)
    reader = _READERS.get(sys.platform if platform is None else platform)
    try:
        values = reader(run) if reader else None
    except Exception:  # vnx-silent-except: a failed runner is an unavailable measurement, never a value
        values = None
    if values is None:
        return {"measured_at": measured_at, "swap_used_mb": None,
                "compressor_gb": None, "status": "unavailable"}
    return {"measured_at": measured_at,
            "swap_used_mb": round(values[0] / 1024 ** 2, 3),
            "compressor_gb": round(values[1] / 1024 ** 3, 3),
            "status": "ok"}
