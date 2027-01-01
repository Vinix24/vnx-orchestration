"""The evidence of the canary night, and the actions of ``vnx launcher`` (ADR-111 decisions 3 and 4).

Nothing here skips the evidence: without it the way on is a cancel, or another night.
"""
from __future__ import annotations

import contextlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, Optional

import launcher_state as ls
from ndjson_io import TORN_TAIL_CLOSED, scan_ndjson_lines


def _time(value: object) -> Optional[datetime]:
    """A time with a zone; None for everything else, which ``_fault`` refuses."""
    with contextlib.suppress(TypeError, ValueError):
        when = datetime.fromisoformat(value)
        return when if when.utcoffset() is not None else None
    return None


def _fault(row: Dict[str, object], canary: ls.Canary) -> Optional[str]:
    """Why ``row`` does not prove ``canary``, or None when every value is the one that decision 4 asks for."""
    for name in ("tree", "project_id", "script"):
        if row.get(name) != getattr(canary, name):
            return f"{name} is {row.get(name)!r} and not {getattr(canary, name)!r}"
    shown = {"staged_at": canary.staged_at, "started_at": row.get("started_at"), "ended_at": row.get("ended_at")}
    times = {name: _time(value) for name, value in shown.items()}
    if without := [name for name, when in times.items() if when is None]:
        return f"{without[0]} is {shown[without[0]]!r}, which is no time with a zone"
    if not times["staged_at"] < times["started_at"] <= times["ended_at"] <= datetime.now(timezone.utc):
        return f"staged_at, started_at, ended_at and now are not in that order: {shown}"
    if type(row.get("exit_code")) is not int or row["exit_code"] != 0:  # False == 0 in Python
        return f"exit_code is {row.get('exit_code')!r} and not 0"
    if row.get("end_line") is not True:
        return f"end_line is {row.get('end_line')!r} and not true"
    return None


def evidence(store: Path, canary: ls.Canary) -> Dict[str, object]:
    """The line that proves ``canary``: the newest one of its staging. ``LauncherStateError`` says why none does.

    A torn last line was not written. Any other line that cannot be read, or that names no staging, refuses them
    all: it could be the one that says that the run failed.
    """
    path, newest, number = Path(store) / ls.RUNS, None, 0
    try:
        data = path.read_bytes()
        for number, raw, row, error, _torn in scan_ndjson_lines(data[:data.rfind(b"\n") + 1]):
            if error is not None and raw.endswith(TORN_TAIL_CLOSED):
                continue
            if error is not None or not isinstance(row, dict) or not ls._text(row.get("staging_id")):
                raise ls.LauncherFileInvalid(path, f"cannot be used: line {number} is no line of evidence")
            if row["staging_id"] == canary.staging_id:
                newest = number, row
    except FileNotFoundError:
        raise ls.LauncherStateError(f"no canary has run yet: {path} is missing") from None
    except (OSError, ValueError, RecursionError) as exc:
        raise ls.LauncherFileInvalid(path, f"cannot be read after line {number}: {exc}") from exc
    if newest is None:
        raise ls.LauncherStateError(f"{path} holds no run of {canary.tree} since it was staged at {canary.staged_at}")
    if fault := _fault(newest[1], canary):
        raise ls.LauncherStateError(f"line {newest[0]} of {path}, the newest run of {canary.tree}, is no evidence: {fault}")
    return newest[1]


def change(store: Path, action: str, *, dry_run: bool = False, say: Callable[[str], None] = print) -> None:
    """Do ``promote``, ``cancel`` or ``rollback``, or raise before the first write. A dry run takes no lock.

    The evidence is read under the lock and before the intent, so no staging comes between it and the write. When
    the same action stopped halfway and is finished here, that was the action: a second rollback would go too far.
    """
    store, mark = Path(store), "[dry-run] " if dry_run else ""
    with contextlib.nullcontext() if dry_run else ls.locked(store) as held:
        state, closed = ls.preview(store) if dry_run else ls.close_intent(held)
        if closed:
            say(f"{mark}the {closed['action']} to {closed['new_tree']} that stopped halfway: {closed['phase']}")
            if closed["action"] == action and closed["phase"] in ls.FINISHED:
                return
        _kind, _staging_id, old, new = ls._plan(store, action, state, {})
        if new is not None:
            ls._check_release(store, new, store / ls.TREE)
        if action == "promote":
            evidence(store, state.canary)
        say(mark + (f"{action}: launcher-tree goes from {old} to {new}" if new is not None
                    else f"{action}: the candidate {old} goes, launcher-tree stays at {state.tree}"))
        if not dry_run:
            ls.write(held, action)
            say(f"[ok] launcher-tree names {new} (was {old})" if new is not None
                else f"[ok] the candidate {old} is gone, launcher-tree names {state.tree}")


def status(store: Path) -> Dict[str, object]:
    """What the launcher files say, after the end that the next write gives to an action that stopped halfway."""
    store = Path(store)
    state, closed = ls.preview(store)
    written = [row for row in state.rows if row["phase"] in ls.FINISHED and row["action"] not in ("stage", "cancel")]
    candidate = reason = None
    if state.canary:
        try:
            evidence(store, state.canary)
        except ls.LauncherStateError as exc:
            reason = " ".join(str(exc).split())
        candidate = {**state.canary._asdict(), "can_promote": reason is None, "reason": reason}
    return {"store": str(store), "launcher_tree": state.tree, "written": written[-1] if written else None,
            "candidate": candidate, "promotions": ls._promotions(store, state.rows)[-ls.KEPT_PROMOTIONS:],
            "stopped": closed}
