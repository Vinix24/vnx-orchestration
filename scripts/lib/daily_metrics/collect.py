"""The daily-metrics collector: discovery, the day document, lock and beacon.

``discover_sources`` imports every ``*.py`` in the sources directory except
``__init__`` and keeps the modules that expose a callable
``collect(ctx) -> Mapping[str, ScalarMetric | KeyedMetric]`` (decision 4). A
module that fails to import, or whose ``collect`` raises, is never skipped:
its ids stay missing with a ``source_import_failed`` reason, which
``metric.is_transient_reason`` marks transient, so the day stays
``incomplete`` and is retried until every source has landed.

``collect_day`` builds one day document: exactly the ids of
``metric.REQUIRED``, each produced record as ``to_dict()``, each id no source
produced as a scalar unknown record with ``source "daily_metrics.collect"``.
An id outside ``REQUIRED`` is dropped and listed in ``details.unexpected_ids``.

The run lock is an exclusive non-blocking ``fcntl.flock`` on
``<store root>/.lock`` held for the whole run (decision 20). ADR-097 replaces
decision 29: the per-project beacon owes a measurement at least every 36 h.
"""

from __future__ import annotations

import fcntl
import importlib.util
import json
import os
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from types import ModuleType
from typing import Any

from daily_metrics import days, metric
from daily_metrics.github_fetch import RunReadFailure
from daily_metrics.store import DayStore
from health_beacon import HealthBeacon

SOURCES_DIR = Path(__file__).resolve().parent / "sources"
COLLECTOR_SOURCE = "daily_metrics.collect"
BEACON_DETAILS_FINAL = "final_count"
BEACON_DETAILS_DAYS = "counted_days"
BEACON_SETTLED_WINDOW = 3
BEACON_MAX_AGE_SECONDS = 36 * 3600


@dataclass(frozen=True)
class SourceFailure:
    """A source module that raised on import, with the exception class name."""

    module: str
    exception: str


class CollectContext:
    """The inputs one source collection needs; ``project_root`` resolves lazily."""

    def __init__(self, project_id: str, day: date, now: datetime) -> None:
        self.project_id = project_id
        self.day = day
        self.now = now
        self._project_root: Path | None = None

    def project_root(self) -> Path:
        """The checkout for ``project_id``, resolved on first use (decision 12)."""
        if self._project_root is None:
            from launchd_project_root import resolve_project_root

            self._project_root = resolve_project_root(self.project_id)
        return self._project_root


def sources_dir() -> Path:
    """The sources directory: ``SOURCES_DIR``, read at call time."""
    return SOURCES_DIR


def load_module(qualified_name: str, path: Path) -> ModuleType:
    """Run ``path`` as ``qualified_name``, registered before it executes.

    ``dataclasses`` resolves string annotations through ``sys.modules``, so a
    module with ``from __future__ import annotations`` and a dataclass fails if
    it is not registered first. A failed import drops that entry (only if it
    still points here) and re-raises. A missing spec or loader raises
    ``ImportError``.
    """
    spec = importlib.util.spec_from_file_location(qualified_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"no import spec or loader for {qualified_name} at {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[qualified_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        if sys.modules.get(qualified_name) is module:
            del sys.modules[qualified_name]
        raise
    return module


def _load_source(path: Path) -> tuple[str, ModuleType | None, str | None]:
    """Load one source module; ``(name, module|None, exception_class|None)``.

    A module without a callable ``collect`` is not a source and is not a
    failure (``module`` and ``exception`` are both ``None``).
    """
    name = path.stem
    try:
        module = load_module(f"daily_metrics.sources.{name}", path)
    except ImportError:
        return name, None, "ImportError"
    except Exception as exc:  # noqa: BLE001 - an unimportable source is data, not a crash
        return name, None, type(exc).__name__
    if not callable(getattr(module, "collect", None)):
        return name, None, None
    return name, module, None


def discover_sources(path: Path) -> tuple[list[ModuleType], list[SourceFailure]]:
    """Import every ``*.py`` in ``path`` except ``__init__`` (decision 4).

    Returns ``(modules, failures)``: the modules with a callable ``collect``,
    and the failures (a module that raised on import, with its exception
    class). A failure is never skipped -- the caller turns its missing ids
    into ``unknown`` records.
    """
    path = Path(path)
    modules: list[ModuleType] = []
    failures: list[SourceFailure] = []
    if not path.is_dir():
        return modules, failures
    for file in sorted(path.glob("*.py")):
        if file.name == "__init__.py":
            continue
        name, module, exception = _load_source(file)
        if exception is not None:
            failures.append(SourceFailure(name, exception))
        elif module is not None:
            modules.append(module)
    return modules, failures


def _missing_reason(failed: Mapping[str, str]) -> str:
    """The reason for an id no source produced (decision 4)."""
    if failed:
        return f"source_import_failed:{','.join(sorted(failed))}"
    return "source_import_failed:no_source"


def _unknown_record(metric_id: str, failed: Mapping[str, str]) -> metric.ScalarMetric:
    details: dict[str, Any] = {}
    if failed:
        details["failed_sources"] = dict(failed)
    return metric.ScalarMetric(
        value=None,
        source=COLLECTOR_SOURCE,
        unknown_reason=_missing_reason(failed),
        details=details,
    )


def _record_dict(record: Any) -> dict[str, Any]:
    if isinstance(record, (metric.ScalarMetric, metric.KeyedMetric)):
        return record.to_dict()
    return dict(record)


def collect_day(ctx: CollectContext) -> dict[str, Any]:
    """Build the day document for ``ctx.day`` (decision 2)."""
    modules, failures = discover_sources(sources_dir())
    failed = {failure.module: failure.exception for failure in failures}
    produced: dict[str, Any] = {}
    unexpected: list[str] = []

    for module in modules:
        name = module.__name__.rsplit(".", 1)[-1]
        try:
            result = module.collect(ctx)
        except Exception as exc:  # noqa: BLE001 - a raising collect keeps its ids missing
            failed[name] = type(exc).__name__
            continue
        if not isinstance(result, Mapping):
            continue
        for metric_id, record in result.items():
            if metric_id in metric.REQUIRED:
                produced[metric_id] = record
            else:
                unexpected.append(metric_id)

    metrics: dict[str, Any] = {}
    for metric_id in sorted(metric.REQUIRED):
        if metric_id in produced:
            metrics[metric_id] = _record_dict(produced[metric_id])
        else:
            metrics[metric_id] = _unknown_record(metric_id, failed).to_dict()

    status = metric.day_status(metrics)
    document: dict[str, Any] = {
        "schema": 1,
        "project_id": ctx.project_id,
        "day": ctx.day.isoformat(),
        "collected_at": ctx.now.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        "backfilled": days.is_backfilled(ctx.day, ctx.now),
        "metrics": metrics,
        "status": status,
        "details": {},
    }
    if unexpected:
        document["details"]["unexpected_ids"] = sorted(set(unexpected))
    return document


@contextmanager
def run_lock(store_root: Path) -> Iterator[bool]:
    """An exclusive non-blocking ``flock`` on ``<store root>/.lock`` (decision 20).

    Yields ``True`` when the lock is acquired, ``False`` when another run
    holds it. The caller reports ``skipped: locked`` and exits 0 on ``False``.
    """
    store_root = Path(store_root)
    store_root.mkdir(parents=True, exist_ok=True)
    lock_path = store_root / ".lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def write_beacon(state_dir: Path, store: DayStore, now: datetime) -> None:
    """Write the periodic ``daily_metrics`` beacon (ADR-097).

    ``fail`` when none of the last three settled days has a ``final`` file,
    else ``ok``; the counted days are carried in ``details``.
    """
    beacon = HealthBeacon(state_dir, "daily_metrics", BEACON_MAX_AGE_SECONDS)
    counted = days.completed_days(now)[-BEACON_SETTLED_WINDOW:]
    final_days = [day for day in counted if store.is_final(day.isoformat())]
    beacon.heartbeat(
        "fail" if not final_days else "ok",
        {
            BEACON_DETAILS_DAYS: [day.isoformat() for day in counted],
            BEACON_DETAILS_FINAL: len(final_days),
            "project_id": store.project_id,
            "reason": None if final_days else "no_final_settled_day",
        },
    )


def collect_ci_runs(project_id, now, state_dir, *, project_root=None, runner=None):
    """Isolated nightly writer: failure is visible without stopping day metrics."""
    try:
        from config_registry import resolve_with_source
        from config_store_db import make_db_resolver
        from daily_metrics.sources.ci_runs import write_runs
        from vnx_paths import resolve_central_data_dir

        resolve_central_data_dir(project_id)
        resolver = make_db_resolver(lambda _pid: state_dir, raise_on_error=True)
        values = []
        for key in ("VNX_CI_RECORD_MAX_CALLS", "VNX_CI_WORKFLOWS", "VNX_CI_JUNIT_ARTIFACT",
                    "VNX_CI_RUNS_MAX_UNREADABLE"):
            value, source = resolve_with_source(key, project_id, resolver, strict_resolver=True)
            if value is None:
                raise ValueError(f"{key}: {source}")
            values.append(value)
        window = days.completed_days(now)
        root = project_root if project_root is not None else CollectContext(project_id, window[0], now).project_root()
        result = write_runs(project_id, window[0], window[-1], now=now, project_root=root,
                            state_dir=state_dir, max_calls=int(values[0]), workflows=values[1],
                            artifact=values[2], runner=runner, max_unreadable=int(values[3]))
    except Exception as exc:  # vnx-silent-except: nightly CI writer failure is reported; other metrics must continue
        reason = "rate_limited" if isinstance(exc, RunReadFailure) and str(exc) == "rate_limited" else "writer_failed"
        result = dict(project_id=project_id, coverage="incomplete", population_total=None,
                      reason=reason, error=f"{type(exc).__name__}: {exc}", skipped_attempts=[])
        try:
            HealthBeacon(Path(state_dir).parent, "ci_runs", BEACON_MAX_AGE_SECONDS).heartbeat_strict("fail", result)
        except OSError as beacon_error:  # vnx-silent-except: stderr retains evidence when the beacon store is unwritable
            result["beacon_error"] = str(beacon_error)
    print(json.dumps({"ci_runs": result}), file=sys.stderr)
    return result


def collect_local_gate_runs(project_id, now, state_dir, *, github_result=None, project_root=None):
    """Isolated nightly writer for a project whose PR gate is local (ADR-097 M9).

    Runs next to ``collect_ci_runs``; the shared ``ci_runs`` beacon carries both results
    (the GitHub one as written, the local one under ``local_gate``). A failure is a beacon,
    never an exception, so the other metrics continue.
    """
    from daily_metrics.sources.local_gate_runs import LOCAL_GATE_PROJECTS

    if project_id not in LOCAL_GATE_PROJECTS:
        return None
    try:
        from daily_metrics.sources.local_gate_runs import write_local_runs

        window = days.completed_days(now)
        root = project_root if project_root is not None else CollectContext(project_id, window[0], now).project_root()
        result = write_local_runs(project_id, window[0], window[-1], now=now, project_root=root,
                                  state_dir=state_dir, beacon=False)
    except Exception as exc:  # vnx-silent-except: nightly local-gate writer failure is reported; other metrics must continue
        result = dict(project_id=project_id, gate="local", coverage="incomplete", reason="writer_failed",
                      error=f"{type(exc).__name__}: {exc}")
    merged = dict(github_result or {}, local_gate=result)
    failed = bool(result.get("reason") or (github_result or {}).get("reason"))
    try:
        HealthBeacon(Path(state_dir).parent, "ci_runs", BEACON_MAX_AGE_SECONDS).heartbeat_strict(
            "fail" if failed else "ok", merged)
    except OSError as beacon_error:  # vnx-silent-except: stderr retains evidence when the beacon store is unwritable
        result["beacon_error"] = str(beacon_error)
    print(json.dumps({"ci_runs_local_gate": result}), file=sys.stderr)
    return result
