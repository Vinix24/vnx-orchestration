"""deliverable_rows.py — the insert of a new deliverable; the caller owns connection and transaction (ADR-131, O7)."""
from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Any, Mapping

import actor_class
import tracks
from delivery_identity import delivery_identity_fields
from plan_scope import _has_col, _has_table


def insert_proposed(
    conn: sqlite3.Connection, *, dispatch_id: str, project_id: str, track_id: str,
    metadata: Mapping[str, Any], now: str,
) -> None:
    """Write one ``proposed`` deliverable and its ``deliverable_created`` event.

    ``metadata`` needs ``title`` and ``output_kind``; ``output_kind`` goes to its own column, every other key
    to ``metadata_json``. A column or event table the store lacks is left out. Raises ``TrackNotFoundError``
    for an unknown track, ``KeyError`` for a missing key and ``sqlite3.IntegrityError`` for an id that exists.
    """
    output_kind, title = metadata["output_kind"], metadata["title"]
    stored = {key: value for key, value in metadata.items() if key != "output_kind"}
    tracks.require_track(conn, track_id, project_id)
    row = {"dispatch_id": dispatch_id, "project_id": project_id, "state": "proposed", "track": track_id,
           "metadata_json": json.dumps(stored), "created_at": now, "updated_at": now}
    later = {"output_kind": output_kind, "output_ref": f"{output_kind}:{dispatch_id}", "operator_approved_at": None}
    row.update({col: value for col, value in later.items() if _has_col(conn, "dispatches", col)})
    tracks.insert_row(conn, "dispatches", row)
    if not _has_table(conn, "coordination_events"):
        return
    event = {
        "event_id": uuid.uuid4().hex[:16], "event_type": "deliverable_created", "entity_type": "dispatch",
        "entity_id": dispatch_id, "from_state": None, "to_state": "proposed", "actor": "operator",
        "reason": f"deliverable add: {title!r}", "occurred_at": tracks._now_utc(),
        "metadata_json": json.dumps({**delivery_identity_fields(dispatch_id, project_id),
                                     "actor_class": actor_class.derive()}),
    }
    if _has_col(conn, "coordination_events", "project_id"):
        event["project_id"] = project_id
    tracks.insert_row(conn, "coordination_events", event)
