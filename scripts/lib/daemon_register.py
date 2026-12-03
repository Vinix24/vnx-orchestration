"""Daemon register — the single source of truth for VNX's supervised daemons.

The register is an explicit table (``_REGISTER`` below), not a parse of the
supervisor shell. It used to parse ``start_all()`` in
``scripts/vnx_supervisor_simple.sh``; that parser failed in three ways (a
renamed function, a quote-style edit that silently turned nine entries into
zero, a conditional branch that needed special handling) and every daemon
removal of the ``tmux-laag-opruimen`` track would have had to edit it. With a
table, removing a daemon is deleting one row.

Each row carries a **state**:

  - ``active``  — ``start_all()`` starts it today. Listed in the generated
    docs and (unless ``expected=False``) measured by ``measure_daemon_liveness``.
  - ``parked``  — the code exists but nothing starts it. Kept visible so the
    parking is a recorded fact, not a missing row; not measured.
  - ``retired`` — removed from the system. Kept only as a tombstone while a
    consumer is still being migrated; not listed, not measured.

``read_daemon_register()`` returns the ``active`` rows by default; pass
``states=`` for the others. A malformed table (unknown state, duplicate name,
a row with no scripts, no row in the requested states) raises ``ValueError``:
an empty or broken register must never read as "this project runs no
daemons".

While ``vnx_supervisor_simple.sh`` still exists, ``tests/test_daemon_register.py``
holds the table to ``start_all()`` (every active row must be started there and
the reverse), so the table cannot drift from the supervisor unnoticed.

``measure_daemon_liveness()`` is the second half: for each register entry,
determine whether a matching process is actually running right now, using a
single ``psutil.process_iter()`` pass (already a project dependency — see
``scripts/intelligence_daemon_monitor.py``) rather than one ``pgrep`` subprocess
per daemon. A daemon's state is one of three, not two: ``"running"``,
``"absent"``, or ``"unknown"`` — "unknown" is its own branch for when
liveness genuinely cannot be measured (psutil unavailable, or process
enumeration itself raised), not a silent default toward either of the other
two. Conflating "could not check" with "not running" would be exactly the
kind of loud-but-wrong claim this module exists to prevent.

Failing to produce a measurement is handled loudly and separately:

  1. **The register is malformed** — ``read_daemon_register()`` raises
     ``ValueError``; ``measure_daemon_liveness()`` turns that into
     ``overall: "unknown"`` with a ``reason``, never ``"ok"``.
  2. **The measurement itself cannot run** — process enumeration raises, or
     psutil is unavailable. ``measure_daemon_liveness()`` returns
     ``overall: "unknown"`` via ``_all_unknown()`` rather than raising,
     because by this point a caller already has a real register and wants a
     best-effort answer, not an exception.
"""
from __future__ import annotations

import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Optional, Sequence, Tuple

STATE_ACTIVE = "active"
STATE_PARKED = "parked"
STATE_RETIRED = "retired"
VALID_STATES = frozenset({STATE_ACTIVE, STATE_PARKED, STATE_RETIRED})


@dataclass(frozen=True)
class DaemonSpec:
    """One daemon row of the register.

    ``scripts`` carries every candidate script name for this daemon name —
    normally one, but ``queue_watcher`` has two (the
    ``VNX_QUEUE_POPUP_ENABLED`` branch selects between
    ``queue_popup_watcher.sh`` and ``queue_auto_accept.sh``). Liveness
    matching treats these as alternatives: the daemon is "running" if a
    process matching ANY of its scripts is found.

    ``expected`` is False for a daemon the supervisor still starts but whose
    absence is the normal state (see ``NOT_EXPECTED_DAEMONS``). ``line`` is the
    row's own line in this file, so generated docs can cite it.
    """

    name: str
    scripts: Tuple[str, ...]
    conditional: bool = False
    line: Optional[int] = None
    state: str = STATE_ACTIVE
    expected: bool = True


def _row(
    name: str,
    *scripts: str,
    conditional: bool = False,
    state: str = STATE_ACTIVE,
    expected: bool = True,
) -> DaemonSpec:
    # sys._getframe(1).f_lineno is the row's own line in this file: the table
    # cites itself, so the citation moves with the row.
    return DaemonSpec(
        name=name, scripts=scripts, conditional=conditional,
        line=sys._getframe(1).f_lineno, state=state, expected=expected,
    )


# Daemons that ``start_all()`` still launches but that only the tmux era needed:
# dispatching, ACK tracking and popups all live in the headless door now, the
# dashboard generator is a convenience view, and only ``receipt_processor``
# (plus the launchd jobs measured separately) is still owed. Their absence is
# the normal state, so they carry ``expected=False`` and must not floor
# ``system_health`` at degraded. ``read_daemon_register`` keeps listing them (it
# documents what the supervisor starts); only the liveness expectation drops them.
_REGISTER: Tuple[DaemonSpec, ...] = (
    _row("dispatcher", "dispatcher_minimal.sh", expected=False),
    _row("smart_tap", "smart_tap_json_translator.sh", expected=False),
    _row("receipt_processor", "receipt_processor.sh"),
    _row("heartbeat_ack_monitor", "heartbeat_ack_monitor.py", expected=False),
    _row("queue_watcher", "queue_popup_watcher.sh", "queue_auto_accept.sh", conditional=True, expected=False),
    _row("dashboard", "generate_valid_dashboard.sh", expected=False),
    _row("state_manager", "unified_state_manager.py", expected=False),
    _row("intelligence_daemon", "intelligence_daemon.py", expected=False),
    _row("recommendations_engine", "recommendations_engine_daemon.sh", expected=False),
)

NOT_EXPECTED_DAEMONS = frozenset(spec.name for spec in _REGISTER if not spec.expected)


def _validate(table: Sequence[DaemonSpec]) -> None:
    seen = set()
    for spec in table:
        if spec.state not in VALID_STATES:
            raise ValueError(
                f"daemon register row {spec.name!r} has unknown state {spec.state!r} "
                f"(valid: {sorted(VALID_STATES)})"
            )
        if not spec.name or not spec.scripts or not all(spec.scripts):
            raise ValueError(f"daemon register row {spec.name!r} names no script")
        if spec.name in seen:
            raise ValueError(f"daemon register names {spec.name!r} twice")
        seen.add(spec.name)


def read_daemon_register(
    states: Iterable[str] = (STATE_ACTIVE,),
    *,
    table: Optional[Sequence[DaemonSpec]] = None,
) -> Tuple[DaemonSpec, ...]:
    """Return the register rows in the given ``states`` (default: ``active``).

    Raises ``ValueError`` when the table is malformed (see module docstring),
    when ``states`` names a state that does not exist, or when no row is in
    the requested states — an empty result is a failed read wearing an empty
    register's clothes, never "zero daemons expected". ``table`` lets a test
    hand in its own rows; production callers use the module table.
    """
    wanted = tuple(states)
    unknown = [s for s in wanted if s not in VALID_STATES]
    if unknown:
        raise ValueError(f"unknown daemon register state(s) {unknown!r}")
    rows = _REGISTER if table is None else tuple(table)
    _validate(rows)
    selected = tuple(spec for spec in rows if spec.state in wanted)
    if not selected:
        raise ValueError(
            f"daemon register has no row in state(s) {list(wanted)!r} — "
            "an empty register is a failed read, not zero expected daemons"
        )
    return selected


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _all_unknown(register: Sequence[DaemonSpec], *, reason: str) -> Dict[str, Any]:
    daemons = {
        spec.name: {"expected": True, "state": "unknown", "pid": None, "since": None}
        for spec in register
    }
    return {"overall": "unknown", "daemons": daemons, "reason": reason}


def measure_daemon_liveness(
    register: Optional[Sequence[DaemonSpec]] = None,
) -> Dict[str, Any]:
    """Measure whether each registered daemon currently has a running process.

    Returns ``{"overall": "ok"|"fail"|"unknown", "daemons": {name: {...}}}``.
    ``overall`` is ``"fail"`` when at least one expected daemon is confirmed
    absent (a real, measured problem — the exact "nine daemons show 0
    processes and nothing says so" case this dispatch closes), ``"unknown"``
    when liveness could not be measured at all (psutil unavailable, or
    process enumeration itself raised — never silently reported as "ok").

    With ``register=None`` the expectation is the register's active rows minus
    ``NOT_EXPECTED_DAEMONS``; an explicit ``register`` is measured as given.
    """
    if register is None:
        try:
            register = tuple(
                spec for spec in read_daemon_register()
                if spec.expected
            )
        except ValueError as exc:
            return {"overall": "unknown", "daemons": {}, "reason": f"register unreadable: {exc}"}

    try:
        import psutil
    except ImportError as exc:
        return _all_unknown(register, reason=f"psutil unavailable: {exc}")

    matches: Dict[str, Tuple[Optional[int], Optional[float]]] = {}
    try:
        for proc in psutil.process_iter(["pid", "cmdline", "create_time"]):
            try:
                info = proc.info
                cmdline = info.get("cmdline") or []
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue
            if not cmdline:
                continue
            # Exact basename match per argv token, NOT a substring search over
            # the joined command line: a `claude -p <prompt>` worker process
            # (this dispatch's own process, or a sibling worker's) carries its
            # full instruction text as a single argv element, and that prose
            # routinely NAMES these very script filenames (e.g. this file's
            # own docstring/dispatch instructions). A substring match against
            # that blob self-matches every daemon as "running" on the wrong
            # PID -- measured directly while building this module (all nine
            # matched the current `claude -p` worker PID). Basename equality
            # on a single token only matches the real
            # `nohup python /.../heartbeat_ack_monitor.py &` invocation shape.
            basenames = {Path(tok).name for tok in cmdline if tok}
            for spec in register:
                if spec.name in matches:
                    continue
                if any(script in basenames for script in spec.scripts):
                    matches[spec.name] = (info.get("pid"), info.get("create_time"))
    except Exception as exc:  # vnx-silent-except: process enumeration is best-effort; a failure mid-scan must still yield "unknown", not a false "absent"
        return _all_unknown(register, reason=f"process enumeration failed: {exc}")

    daemons: Dict[str, Any] = {}
    absent = False
    for spec in register:
        hit = matches.get(spec.name)
        if hit is not None:
            pid, create_time = hit
            daemons[spec.name] = {
                "expected": True,
                "state": "running",
                "pid": pid,
                "since": _iso(create_time) if create_time else None,
            }
        else:
            absent = True
            daemons[spec.name] = {
                "expected": True,
                "state": "absent",
                "pid": None,
                "since": None,
            }

    return {"overall": "fail" if absent else "ok", "daemons": daemons}


__all__ = ["DaemonSpec", "NOT_EXPECTED_DAEMONS", "read_daemon_register", "measure_daemon_liveness"]
