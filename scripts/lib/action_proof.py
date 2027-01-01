"""The proof of one process (ADR-123): the daily check of its project, one line in the ledger of the box (decision 13)."""
from __future__ import annotations

import contextlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

import action_content
import action_ledger as al
import action_ledger_write as w
from action_classes import ActionRefused
from action_offer import _form, _need

_FORM = {name: al.DAY_CHECKED[name] for name in ("day", "ran", "items_in", "items_offered", "items_incomplete")}


def parse(data: bytes) -> Dict[str, Any]:
    """One JSON object that may hold numbers; no key twice at any level, no ``NaN`` and no ``Infinity``."""
    value = None
    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=action_content._object, parse_constant=int)
    except (ValueError, RecursionError, ActionRefused):  # int("NaN") is a ValueError
        pass  # vnx-silent-except: refused on the next line, because the error of the parser may hold the input
    _need(isinstance(value, dict), "input_invalid")
    return value


def _on_all_day(state_dir: Path, project_id: str, day: str) -> bool:
    """An error when the past of the switch cannot be told."""
    db, own = (Path(state_dir) / "runtime_coordination.db").absolute(), (project_id, "VNX_BUSINESS")
    with contextlib.closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")  # both tables as they were at one moment
        rows = conn.execute("SELECT * FROM project_config_audit WHERE project_id = ? AND config_key = ? ORDER BY id",
                            own).fetchall()
        current = conn.execute("SELECT config_value, approval_id FROM project_config WHERE project_id = ? "
                               "AND config_key = ?", own).fetchone()
    start = datetime.strptime(day, "%Y-%m-%d")
    on, stands, last = False, None, None  # without a row the switch is its default, off
    for row in rows:
        at = datetime.strptime(row["changed_at"], "%Y-%m-%dT%H:%M:%S.%fZ")  # the one form that the store writes
        if row["operation"] not in ("set", "unset") or (last is not None and at < last):
            raise ValueError("a row that cannot be judged")
        if at > start and row["old_value"] != (stands[0] if stands else None):
            raise ValueError("a row is missing before this one")
        stands, last = None if row["operation"] == "unset" else (row["new_value"], row["approval_id"]), at
        if at < start + timedelta(days=1):
            approved = stands is not None and isinstance(stands[1], str) and bool(stands[1].strip())
            on = approved and stands[0] == "on" and (on or at <= start)  # once off within the day stays off
    if stands != (None if current is None else tuple(current)):
        raise ValueError("the rows do not lead to the value of now")
    return on


def box(state_dir: Path, project_id: str, day: str) -> str:
    """Was ``VNX_BUSINESS`` ``on`` for the whole UTC ``day``: ``on``, ``not_on`` or ``unknown``. It writes nothing."""
    try:
        return "on" if _on_all_day(state_dir, project_id, day) else "not_on"
    except (sqlite3.Error, ValueError, TypeError, IndexError):  # IndexError: a column is not there
        return "unknown"  # a word of its own in the ledger, and the report breaks the day on it


def check(data: Any, *, project_id: str, state_dir: Path, now: datetime,
          stands: Optional[List[Mapping[str, Any]]] = None) -> bool:
    """Writes the check of yesterday. True when the same one stands already; another one is refused.

    ``stands`` gets the line that holds for the day, the earlier one for a repeated check."""
    w._aware(now)
    _form(data, _FORM)
    for name in ("items_offered", "items_incomplete"):
        _need(data[name] <= data["items_in"], "input_invalid", name)
    yesterday = now.astimezone(timezone.utc).date() - timedelta(days=1)
    _need(data["day"] == yesterday.isoformat(), "day_not_open")
    line = {"proposal_id": None, "event": "day_checked", **data, "box": box(state_dir, project_id, data["day"])}
    earlier: List[Mapping[str, Any]] = []

    def build(picture: al.Fold) -> List[Mapping[str, Any]]:
        earlier.extend(one for one in picture.lines if one["event"] == "day_checked" and one["day"] == data["day"])
        _need(all(one[name] == data[name] for one in earlier for name in _FORM), "already_checked")
        return [] if earlier else [line]

    w.transact(Path(state_dir) / "action_proposals.ndjson", project_id, build, now=now)
    if stands is not None:
        stands.extend(earlier or [line])
    return bool(earlier)
