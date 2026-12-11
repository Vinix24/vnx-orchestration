"""config_runtime — the runtime-process façade over config_registry (P0 PR 6).

The dashboard wires its own DB resolver explicitly (api_config). The RUNTIME processes — the door,
the intelligence daemon, the headless trigger, the receipt processor — instead read their operator
toggles through this module, which lazily wires config_registry's DB layer for THIS process's project
the first time a value is read. The result: a value an operator flips in the dashboard is honoured by
the runtime, while an un-set flag resolves exactly as the env-only world did (behaviour-preserving).

Single-tenant: one runtime process serves one project. ``autowire()`` binds the resolver to that
project's state dir + sets it as config_registry's default project, so read-sites call ``get_bool``
/ ``get`` with no project_id. Idempotent and fail-soft (any resolution error leaves the
registry env-only — the runtime never breaks because the config DB is missing) — but fail-soft is
LOUD (a WARNING naming the reason), not silent: a store that cannot be found reads identically to a
flag the operator explicitly turned off unless the miss is logged (OI-1461).
An explicit state dir with no project id is a normal pre-init/test-store fallback (DEBUG).
"""
from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import NamedTuple, Optional

_LIB = str(Path(__file__).resolve().parent)
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)

import config_registry  # noqa: E402  (after the scripts/lib path guard above)

logger = logging.getLogger(__name__)

# Keyed by (state_dir_str, project_id) so a second project in the same process gets its own store.
# Value is True when that (state_dir, project_id) pair is wired; False / absent otherwise.
# Successful re-wires move their pair last so strict_resolver follows the current binding.
_wired_for: "dict[tuple[str, str], bool]" = {}


class WireStatus(NamedTuple):
    """Last :func:`autowire`: ``cause`` None (wired), ``no_project``, ``store_missing`` (project
    known, no runtime_coordination.db) or ``resolver_failed`` (config-een-oppervlak V3.1)."""
    cause: Optional[str]
    project_id: Optional[str]
    state_dir: Optional[str]


_wire_status: Optional[WireStatus] = None


def wire_status() -> Optional[WireStatus]:
    """Why the last :func:`autowire` did or did not wire a store; None before the first call."""
    return _wire_status


def _failed(cause: str, project_id: Optional[str], state_dir: "Path | None") -> bool:
    global _wire_status
    _wire_status = WireStatus(cause, project_id, str(state_dir) if state_dir else None)
    return False


def _resolve_state_dir(state_dir: "str | Path | None") -> "tuple[Optional[Path], Optional[str]]":
    """Resolve the runtime state dir. Order: explicit arg > ``$VNX_STATE_DIR`` > the fabric's
    canonical resolver (``vnx_paths.resolve_paths()["VNX_STATE_DIR"]``) — the same resolver
    ``orphan_sweep.py`` and ``glm_gate.py``'s ``_resolve_data_dir`` chain fall back to.

    Relying solely on the env var (OI-1461) left every process that starts without an explicit
    ``VNX_STATE_DIR`` export unable to see an operator-set ``project_config`` value even though
    ``vnx_paths.resolve_paths()`` finds the exact same store two lines later — a genuine
    review-gate chain stall on a flag that was correctly set in the DB the whole time.
    Returns ``(state_dir, cause)``: cause ``resolver_failed`` when the resolver raised, else None.
    """
    if state_dir:
        return Path(state_dir), None
    env_sd = os.environ.get("VNX_STATE_DIR")
    if env_sd:
        return Path(env_sd), None
    try:
        from vnx_paths import resolve_paths  # type: ignore[import]
        resolved = resolve_paths().get("VNX_STATE_DIR")
    except Exception as exc:
        logger.warning(
            "config_runtime: canonical state-dir resolver (vnx_paths.resolve_paths) failed (%s); "
            "operator config in project_config will NOT be read this process — reads fall back to "
            "env vars / registry defaults only",
            exc,
        )
        return None, "resolver_failed"
    if not resolved:
        logger.warning(
            "config_runtime: canonical state-dir resolver returned no VNX_STATE_DIR; operator "
            "config in project_config will NOT be read this process — reads fall back to env vars "
            "/ registry defaults only"
        )
        return None, None
    return Path(resolved), None


def _resolve_project_id(state_dir: Path, project_id: Optional[str]) -> Optional[str]:
    if project_id:
        return project_id
    env_pid = os.environ.get("VNX_PROJECT_ID")
    if env_pid:
        return env_pid
    try:
        from vnx_paths import project_id_from_state_dir  # type: ignore[import]
        return project_id_from_state_dir(state_dir)
    except Exception:
        return None


def autowire(state_dir: "str | Path | None" = None, project_id: Optional[str] = None) -> bool:
    """Wire the store (:func:`_wire`), then run data-dir guard phase 2 (ADR-093, PR-Q3c).

    Phase 2 sits outside ``_wire``'s fail-soft ``try``: a ``RuntimeError`` from
    ``data_dir_guard.enforce_recorded`` leaves this call instead of becoming ``False``."""
    wired = _wire(state_dir, project_id)
    import data_dir_guard
    data_dir_guard.enforce_recorded(
        _profile_enforced(wired) if data_dir_guard.recorded() is not None else False)
    return wired


def _profile_enforced(wired: bool) -> bool:
    """``VNX_ENFORCEMENT_PROFILE`` for phase 2: the full chain with the strict resolver this call
    wired, else the storeless layers. Never ``enforcement_profile.read()``: that calls autowire.
    An unreadable store or an unknown value reads as enforced (``enforcement_profile._strict``)."""
    import enforcement_profile
    strict = strict_resolver() if wired else None
    if strict is None:
        value, source = enforcement_profile.enforced_storeless()
    else:
        resolver, pid = strict
        value, source = config_registry.resolve_with_source(
            enforcement_profile.KEY, pid, resolver, strict_resolver=True)
    return enforcement_profile._strict(value, source)


def _wire(state_dir: "str | Path | None" = None, project_id: Optional[str] = None) -> bool:
    """Wire config_registry's DB resolver + default project for this runtime process.

    Keyed by (state_dir, project_id): every successful call restores that pair's resolver
    and makes it the latest binding for strict_resolver. Fail-soft — any missing
    state dir / project_id / DB leaves the registry env-only and returns False."""
    global _wired_for, _wire_status
    try:
        sd, cause = _resolve_state_dir(state_dir)
        if sd is None:
            # _resolve_state_dir already logged the reason (env-only miss vs. resolver failure).
            pid = project_id or os.environ.get("VNX_PROJECT_ID") or None
            return _failed(cause or ("store_missing" if pid else "no_project"), pid, None)
        pid = _resolve_project_id(sd, project_id)
        if not pid:
            logger.log(
                logging.DEBUG if state_dir is not None else logging.WARNING,
                "config_runtime: could not resolve a project_id for state_dir=%s; operator config "
                "in project_config will NOT be read this process — reads fall back to env vars / "
                "registry defaults only",
                sd,
            )
            return _failed("no_project", None, sd)
        wire_key = (str(sd), pid)
        if not _wired_for.get(wire_key):
            # First time for this pair: confirm the DB exists before wiring.
            if not (sd / "runtime_coordination.db").exists():
                logger.warning(
                    "config_runtime: no runtime_coordination.db under state_dir=%s (project_id=%s); "
                    "operator config in project_config will NOT be read this process — reads fall "
                    "back to env vars / registry defaults only",
                    sd, pid,
                )
                return _failed("store_missing", pid, sd)
        # Always (re)apply the global registry state for the requested pair, so a switch
        # back to a previously-wired project restores ITS resolver + default — a bare cache
        # hit would otherwise leave the registry pointed at the last-wired project.
        import config_store_db
        resolved = sd
        config_registry.set_db_resolver(config_store_db.make_db_resolver(lambda _pid: resolved))
        config_registry.set_default_project_id(pid)
        _wired_for.pop(wire_key, None)
        _wired_for[wire_key] = True
        _wire_status = WireStatus(None, pid, str(sd))
        return True
    except Exception as exc:
        logger.warning("config_runtime: autowire failed (%s: %s); reads fall back to env vars / "
                       "registry defaults only", type(exc).__name__, exc)
        return _failed("resolver_failed", project_id, None)


def strict_resolver() -> "Optional[tuple[config_registry.DbResolver, str]]":
    """``(raising resolver, project_id)`` for the store this process is wired to, or None.

    The store and project are the ones :func:`autowire` bound (``_wired_for`` plus the registry's
    default project), never a fresh env lookup. The resolver raises on an unreadable store, so a
    caller that asks ``resolve_with_source(..., strict_resolver=True)`` gets ``project_config_error``
    instead of "no row". ``autowire`` itself keeps its non-raising resolver for every other reader.
    None when nothing is wired (no store to read)."""
    pid = config_registry._default_project_id
    if not pid:
        return None
    for state_dir, wired_pid in reversed(list(_wired_for)):
        if wired_pid == pid and _wired_for[(state_dir, wired_pid)]:
            import config_store_db
            sd = Path(state_dir)
            return config_store_db.make_db_resolver(lambda _pid: sd, raise_on_error=True), pid
    return None


def get(key: str, *, strict: bool = False) -> Optional[str]:
    """Resolve a runtime value; strict readers raise ValueError on registry error sources."""
    autowire()
    if strict:
        value, source = config_registry.resolve_with_source(key, strict_resolver=True)
        if source in config_registry.ERROR_SOURCES:
            raise ValueError(f"{key}={value!r}: {source}")
        return value
    return config_registry.get(key)


def get_with_source(key: str) -> tuple[Optional[str], str]:
    """Resolve once, retaining the source for readers with legacy per-consumer defaults."""
    autowire()
    return config_registry.resolve_with_source(key)


def get_bool(key: str, *, state_dir: "str | Path | None" = None) -> bool:
    """Bool view of get(); an explicit state_dir binds its store without git discovery."""
    if not autowire(state_dir=state_dir) and state_dir is not None:
        # An explicit missing store must never reuse a previously bound project.
        config_registry.set_db_resolver(None)
        config_registry.set_default_project_id(None)
    return config_registry.get_bool(key)


def central_db_flag() -> str:
    """``VNX_USE_CENTRAL_DB`` for this process: ``''`` (per-project), ``'1'`` (central) or
    ``'shadow'``. An unrecognised value is returned as is; each caller decides how to read it.
    The one read of the key (config-een-oppervlak PR-7): 11 env reads in 8 files became this."""
    return (get("VNX_USE_CENTRAL_DB") or "").strip()
