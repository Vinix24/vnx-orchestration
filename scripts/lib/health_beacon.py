"""Component health beacon — atomic JSON heartbeat per VNX component.

Each component writes a heartbeat file at:

    <state_dir>/health/<component>.json

with payload:

    {
        "component": "learning_loop",
        "last_run_ts": 1714400000,
        "last_run_iso": "2026-04-30T...Z",
        "status": "ok|stale|fail",
        "details": {...freeform...},
        "expected_interval_seconds": 86400
    }

CI / dashboard reads all beacons via ``all_beacons()`` and flags any whose
age exceeds ``expected_interval_seconds`` as ``stale`` — a beacon older
than its interval is stale regardless of the status it recorded at write
time. Event-driven components (``expected_interval_seconds=None``) trust
the ``status`` field as-is, but only up to ``_EVENT_DRIVEN_MAX_AGE_SECONDS``
(D3a): past that backstop even a self-reported ``ok`` becomes ``unknown`` —
"I cannot verify this beacon's freshness" is its own outcome, not a
favorable default (a beacon with no interval that died mid-``ok`` used to
stay ``ok`` forever).

A self-reported ``status`` that isn't ``ok`` can never make the health
verdict more favorable than what the component itself said (D3a): a
recognized value (``stale``/``fail``/``corrupt``) is honored directly, and
any unrecognized value falls to the unfavorable side (``fail``), never to
``ok``.

Callers that pass ``expected`` (component names that MUST have a beacon —
see ``beacon_register.expected_component_names()``) get a fifth health
value, ``absent``, for any expected name with no beacon on disk at all —
distinct from ``ok``/``stale``/``fail``/``corrupt``/``unknown``, because a
component that never once wrote a beacon is a different, more suspect
condition than one that wrote and then went stale.

Per the dispatch, ``state_dir`` is the VNX data root (typically
``.vnx-data/``), and the module owns the ``health/`` subdirectory below
it. The constructor name preserves the dispatch contract.

Atomic write: payload is serialized to a sibling tmp file under an
``fcntl`` lock, then ``os.replace``'d into place. The lock prevents two
concurrent writers from interleaving JSON bytes; the rename gives
readers an all-or-nothing view. A writer that holds another lock meanwhile
passes ``lock_deadline`` to :meth:`HealthBeacon.heartbeat_strict`, so it
never waits on the beacon's lock past its own bound
(:class:`BeaconLockTimeout`).
"""
from __future__ import annotations

import errno
import fcntl
import json
import math
import os
import time
from pathlib import Path
from typing import Any, Dict, Optional, Sequence

from vnx_paths import project_id_from_state_dir, refuse_real_central_store_write_under_test_runner

# D3a: an event-driven beacon (expected_interval_seconds=None) has no
# interval to measure staleness against, but that must not mean "never
# stale" — a component that wrote once and died is otherwise eternally
# green. 7 days matches this repo's other "this has been silent too long"
# backstop (scripts/receipt_query.py's DEFAULT_RECONCILE_MAX_AGE_DAYS = 7.0)
# and comfortably exceeds any real event-driven cadence measured in this
# fleet (the oldest currently observed, cleanup_worker_exit, fires on every
# dispatch exit).
_EVENT_DRIVEN_MAX_AGE_SECONDS = 7 * 86400

# D3a: statuses a component may self-report that this module recognizes and
# honors directly. Anything else (None, "degraded", "warn", ...) falls to
# the unfavorable side ("fail") rather than defaulting to "ok".
_KNOWN_SELF_REPORTED_STATUSES = {"ok", "fail", "stale", "corrupt"}

# How often a bounded wait on the beacon's lock tries it again (``lock_deadline``).
_LOCK_POLL_SECONDS = 0.05


class BeaconLockTimeout(TimeoutError):
    """The beacon's lock stayed taken until the ``lock_deadline`` of :meth:`HealthBeacon.heartbeat_strict`.

    Nothing was written. An ``OSError``, so :meth:`HealthBeacon.heartbeat`
    swallows it like any other failed write.
    """


def _lock_the_beacon(lock_fd: int, lock_path: Path, deadline: Optional[float]) -> None:
    """``LOCK_EX`` on the beacon's lock: blocking without ``deadline``, else ``LOCK_NB`` retried until then.

    One try is always made, also at or past the deadline; still taken then
    raises :class:`BeaconLockTimeout`. Any other ``OSError`` is raised.
    """
    if deadline is None:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        return
    while True:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            left = deadline - time.monotonic()
            if left <= 0:
                raise BeaconLockTimeout(
                    f"the beacon lock {lock_path} stayed taken until the lock wait ran out: nothing was written"
                ) from None
            time.sleep(min(_LOCK_POLL_SECONDS, left))


def _status_to_health(status: Any) -> str:
    """Map a component's self-reported ``status`` to a health verdict.

    A self-reported status that isn't ``"ok"`` can never be judged more
    favorably than what the component itself said (D3a gap 1). Recognized
    values are honored directly; any unrecognized value (including a
    missing/None status) falls to ``"fail"`` — the unfavorable side, never
    ``"ok"``.
    """
    if isinstance(status, str) and status in _KNOWN_SELF_REPORTED_STATUSES:
        return status
    return "fail"


class HealthBeacon:
    """Writer for a single component's heartbeat file."""

    def __init__(
        self,
        state_dir: Path,
        component: str,
        expected_interval_seconds: Optional[int] = 86400,
    ) -> None:
        self.path = Path(state_dir) / "health" / f"{component}.json"
        refuse_real_central_store_write_under_test_runner(self.path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.component = component
        self.expected_interval = expected_interval_seconds

    def heartbeat(
        self,
        status: str = "ok",
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Atomically write the current heartbeat.

        Best-effort: I/O failures are swallowed so a beacon write never
        breaks the calling component. Callers that need confirmation
        should call :meth:`heartbeat_strict`. A test-isolation violation
        (``TestIsolationGuardError``: a pytest or unittest run about to write
        the real central store) is not an I/O failure and is not swallowed.
        """
        try:
            self.heartbeat_strict(status=status, details=details)
        except OSError:
            pass

    def heartbeat_strict(
        self,
        status: str = "ok",
        details: Optional[Dict[str, Any]] = None,
        *,
        lock_deadline: Optional[float] = None,
    ) -> None:
        """Atomically write the heartbeat, raising on I/O failure.

        Without ``lock_deadline`` the beacon's lock is waited for without a
        bound. With one (a ``time.monotonic()`` value) it is tried until then
        and :class:`BeaconLockTimeout` is raised with nothing written when it
        stayed taken (:func:`_lock_the_beacon`).
        """
        refuse_real_central_store_write_under_test_runner(self.path)
        now = time.time()
        payload: Dict[str, Any] = {
            "component": self.component,
            "last_run_ts": int(now),
            "last_run_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
            "status": status,
            "details": details or {},
            "expected_interval_seconds": self.expected_interval,
        }

        tmp_path = self.path.with_suffix(self.path.suffix + ".tmp")
        lock_path = self.path.with_suffix(self.path.suffix + ".lock")

        # fcntl-locked write: serialise concurrent writers on the same
        # component, so the tmp+rename pair is never interleaved.
        lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
        try:
            _lock_the_beacon(lock_fd, lock_path, lock_deadline)
            with open(tmp_path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, self.path)
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(lock_fd)


def _expected_interval(data: Dict[str, Any], component: str) -> Any:
    """Apply ADR-097 to legacy measurement beacons too; other writers keep their cadence."""
    if component == "daily_metrics":
        from daily_metrics.collect import BEACON_MAX_AGE_SECONDS
        return BEACON_MAX_AGE_SECONDS
    return data.get("expected_interval_seconds")


def _last_run_timestamp(value: Any, component: str, now: float) -> float:
    """Parse the signal; invalid evidence raises TypeError, ValueError or OverflowError."""
    timestamp = float(value)
    if component == "daily_metrics" and (
        isinstance(value, bool) or not math.isfinite(timestamp) or timestamp > now
    ):
        raise ValueError("invalid measurement timestamp")
    return timestamp


def _with_measurement_details(beacons: Dict[str, Dict[str, Any]], state_dir: Path) -> Dict[str, Dict[str, Any]]:
    """Project-scoped presentation and absence reason; age was judged by the shared reader."""
    if "daily_metrics" in beacons:
        measurement = beacons["daily_metrics"]
        measurement["project_id"] = (
            project_id_from_state_dir(state_dir) or project_id_from_state_dir(state_dir / "state") or "unknown"
        )
        age = measurement.get("age_seconds") if measurement["health"] != "corrupt" else None
        measurement["age_hours"] = round(age / 3600, 1) if age is not None else None
        if measurement["health"] == "absent":
            measurement.update(health="fail", reason="never_measured")
    return beacons


def all_beacons(
    state_dir: Path,
    expected: Optional[Sequence[str]] = None,
    parked: Optional[Sequence[str]] = None,
    now: Optional[float] = None,
) -> Dict[str, Dict[str, Any]]:
    """Read all beacons under ``state_dir/health`` and classify each.

    Daily metrics also lives under ``state/health`` below a data root; that
    canonical file wins over a root-level copy. ADR-097 applies the 36 h
    interval even to legacy event-driven files, using this same age check.
    Its overdue/absent verdict is ``fail``, with project, reason and hours.
    An existing beacon is the opt-in signal: both supported paths are opened
    directly, so unreadable signals stay named ``corrupt`` rows even if a glob
    cannot see them. With neither file present, daily metrics is omitted unless
    the caller explicitly expects it. Uninstalled, never-run projects therefore
    gain no expectation from the periodic writer alone.

    Classification rules (in order):
      * unreadable JSON                              -> ``health = "corrupt"``
      * ``expected_interval_seconds`` is None (event-driven) and
        ``age > _EVENT_DRIVEN_MAX_AGE_SECONDS``       -> ``health = "unknown"``
        (D3a: no interval does not mean "never stale" — past this backstop
        we can no longer trust a self-reported status of any kind)
      * ``age > expected_interval_seconds``          -> ``health = "stale"``
        (a beacon older than its interval is stale regardless of the
        status it recorded at write time)
      * otherwise                                    -> ``_status_to_health(status)``
        (self-reported ``ok``/``fail``/``stale``/``corrupt`` honored
        directly; any unrecognized status falls to ``"fail"``, never ``"ok"``)

    ``expected`` (D3a gap 2, optional): component names that MUST have a
    beacon — see ``beacon_register.expected_component_names()``, which leaves
    out event-driven components (``expected_interval_seconds=None``: they owe
    no beacon between two events, so their silence is not ``absent``; a beacon
    they DID write is still read below and keeps its own ``fail``). Any name in
    ``expected`` with no beacon found on disk at all gets a synthetic entry
    with ``health = "absent"``. Mirrors the existing fabric convention (see
    ``worker_permissions.resolve_dispatch_write_scope``): ``None`` means "no
    expectation declared, don't add anything" (fully backward compatible —
    every pre-D3a caller keeps its exact previous output); an empty sequence
    is a real, deliberate "expected nothing" and also adds nothing; a
    populated sequence adds one ``"absent"`` entry per name not found.

    ``parked`` (golf C / C2a, optional): component names that are a
    deliberate operator decision to stop expecting fresh writes from — see
    ``beacon_register.PARKED_COMPONENTS``. A parked component still gets a
    reader like any other (this only changes its HEALTH classification):
    a beacon that would otherwise read ``"stale"``/``"unknown"`` (silence-
    driven) or ``"absent"`` (never wrote) is reported ``"parked"`` instead.
    A parked component that reports a genuine ``"fail"``/``"corrupt"`` while
    fresh is NOT overridden — parking suppresses silence, not a real defect.
    ``None`` (the default) changes nothing, same backward-compatibility
    contract ``expected=None`` already has.
    """
    state_dir = Path(state_dir)
    health_dir = state_dir / "health"

    out: Dict[str, Dict[str, Any]] = {}
    now = time.time() if now is None else now

    daily_paths = (health_dir / "daily_metrics.json", state_dir / "state" / "health" / "daily_metrics.json")
    paths = sorted(set(health_dir.glob("*.json")) - set(daily_paths)) + list(daily_paths)
    if paths:
        for path in paths:
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                if not isinstance(data, dict):
                    raise ValueError("beacon payload not a JSON object")
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                if path in daily_paths and isinstance(exc, FileNotFoundError):
                    try:
                        path.lstat()  # A dangling symlink is a corrupt signal, not absence.
                    except FileNotFoundError:
                        continue
                    except OSError as probe_error:
                        exc = probe_error  # Unverifiable absence stays a named corrupt row.
                out[path.stem] = {
                    "component": path.stem,
                    "health": "corrupt",
                    "error": str(exc),
                }
                continue

            component = "daily_metrics" if path.stem == "daily_metrics" else data.get("component", path.stem)
            if component == "daily_metrics":
                data["component"] = component
            try:
                last_ts_f = _last_run_timestamp(data.get("last_run_ts"), component, now)
            except (TypeError, ValueError, OverflowError):
                out[component] = {**data, "health": "corrupt", "error": "missing or invalid last_run_ts"}
                continue

            age = now - last_ts_f
            data["age_seconds"] = round(age, 1)

            status = data.get("status")
            interval = _expected_interval(data, component)

            if interval is None:
                # Event-driven component: no expected cadence to measure
                # staleness against, but that is not an eternal pass — past
                # the backstop we can no longer trust ANY self-reported
                # status (D3a gap 4, same "age trumps status" precedent as
                # the interval branch below).
                if age > _EVENT_DRIVEN_MAX_AGE_SECONDS:
                    data["health"] = "unknown"
                else:
                    data["health"] = _status_to_health(status)
            else:
                try:
                    interval_f = float(interval)
                except (TypeError, ValueError):
                    interval_f = 86400.0
                if interval_f <= 0:
                    data["health"] = _status_to_health(status)
                elif age > interval_f:
                    # Beacon is older than its expected interval — stale,
                    # regardless of the status it recorded at write time.
                    # A reading older than its interval is untrustworthy.
                    data["health"] = "stale"
                    if component == "daily_metrics":
                        data.update(health="fail", reason="no_measurement_36h")
                else:
                    data["health"] = _status_to_health(status)

            if parked and component in parked and data["health"] in ("stale", "unknown"):
                data["health"] = "parked"

            out[component] = data

    if expected:
        for name in expected:
            if name not in out:
                out[name] = {"component": name, "health": "parked" if parked and name in parked else "absent"}

    return _with_measurement_details(out, state_dir)


_REASON_MAX_CHARS = 200
_DETAILS_COUNT_MAX_KEYS = 8
_REASON_DETAIL_KEYS = ("reason", "error", "message")


def _truncate(value: Any) -> str:
    text = str(value)
    return text if len(text) <= _REASON_MAX_CHARS else text[: _REASON_MAX_CHARS - 3] + "..."


def _details_counts(details: Any) -> Dict[str, int]:
    """Size of every list/dict value in ``details``, never the values themselves."""
    if not isinstance(details, dict):
        return {}
    counts: Dict[str, int] = {}
    for key in sorted(details, key=str):
        value = details[key]
        if isinstance(value, (list, dict)):
            counts[str(key)] = len(value)
            if len(counts) >= _DETAILS_COUNT_MAX_KEYS:
                break
    return counts


def _beacon_reason(beacon: Dict[str, Any]) -> Optional[str]:
    health = beacon.get("health")
    if health == "absent":
        return "expected beacon was never written"
    if health == "parked":
        return "parked by operator decision"
    if health == "corrupt":
        return _truncate(beacon.get("error") or "beacon unreadable")
    if beacon.get("reason"):
        return _truncate(beacon["reason"])
    details = beacon.get("details")
    if isinstance(details, dict):
        for key in _REASON_DETAIL_KEYS:
            text = details.get(key)
            if isinstance(text, str) and text:
                return _truncate(text)
    if health == "stale":
        interval = beacon.get("expected_interval_seconds")
        return f"older than its {interval}s interval" if interval else "no recent write"
    if health == "unknown":
        return "event-driven beacon past its freshness backstop"
    if health == "fail":
        return f"self-reported status {beacon.get('status')!r}"
    return None


def _compact_beacon(beacon: Dict[str, Any]) -> Dict[str, Any]:
    """Bounded per-beacon projection: status, age, reason and counts, never
    the verbatim ``details`` (a beacon can carry thousands of rows there)."""
    return {
        "component": beacon.get("component"),
        "health": beacon.get("health", "corrupt"),
        "status": beacon.get("status"),
        "age_seconds": beacon.get("age_seconds"),
        "reason": _beacon_reason(beacon),
        "details_counts": _details_counts(beacon.get("details")),
        **({key: beacon.get(key) for key in ("project_id", "age_hours")}
           if beacon.get("component") == "daily_metrics" else {}),
    }


def beacon_summary(
    state_dir: Path,
    expected: Optional[Sequence[str]] = None,
    parked: Optional[Sequence[str]] = None,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Return a compact summary suitable for dashboard / CI consumption.

    ``expected``/``parked``/``now`` (a time to judge at, default the present) are forwarded to ``all_beacons`` verbatim — see
    its docstring for the None/empty/populated distinction.

    Both new D3a health values feed ``overall`` (the exact trap this
    dispatch closes elsewhere: adding a health value to ``counts`` without
    teaching ``overall`` about it leaves the roll-up silently unchanged).
    ``absent`` — an expected component with no beacon at all — is at least
    as bad as a confirmed ``fail``, so it joins the ``fail`` tier. ``unknown``
    — an event-driven beacon whose freshness can no longer be verified — is
    "can't verify", not "confirmed bad", so it joins the milder ``stale``
    tier instead. Each entry under ``beacons`` is a bounded projection
    (health, status, age, reason, ``details_counts``): ``details`` is never
    copied verbatim, so one beacon with thousands of rows cannot bloat the
    caller. ``all_beacons`` still returns the raw records. ``parked`` (golf C / C2a) deliberately joins NEITHER tier —
    it is an operator decision to stop expecting freshness, not evidence of
    a problem, so it never floors ``overall`` away from ``"ok"``.
    """
    beacons = all_beacons(state_dir, expected=expected, parked=parked, now=now)
    counts: Dict[str, int] = {
        "ok": 0, "stale": 0, "fail": 0, "corrupt": 0, "absent": 0, "unknown": 0, "parked": 0,
    }
    for b in beacons.values():
        h = b.get("health", "corrupt")
        counts[h] = counts.get(h, 0) + 1
    overall = "ok"
    if counts.get("fail", 0) or counts.get("corrupt", 0) or counts.get("absent", 0):
        overall = "fail"
    elif counts.get("stale", 0) or counts.get("unknown", 0):
        overall = "stale"
    return {
        "overall": overall,
        "counts": counts,
        "beacons": {name: _compact_beacon(b) for name, b in beacons.items()},
    }


__all__ = ["HealthBeacon", "all_beacons", "beacon_summary"]
