"""ADR-119 decisions 2 and 7: which identity fields of an audit line are not filled.

The table of decision 2 lives here once, per ``(event_type, schema_version)``. Pure:
no file, git, clock or environment. ``lifecycle_count`` decides which lines to ask about.
"""

from __future__ import annotations

from append_receipt_internals.lifecycle import WRITER_SHA_EVENT_TYPES
from identity_block import NONE_GIVEN, NO_TRACK_PREFIX, UNKNOWN
from ledger_schema_version import CURRENT_SCHEMA_VERSION, LIFECYCLE_SCHEMA_VERSION
from receipt_schema import (DISPATCH_FINISHED_EVENT_TYPE, DISPATCH_STARTED_EVENT_TYPE,
                            REPORT_INGESTED_EVENT_TYPE)

MERGE_EVENT_TYPE = "pr_merged"
_COMMON = ("project_id", "track_id", "parent_dispatch", "role", "writer_sha")
_MODEL = ("provider", "model", "model_raw")
# A gate or merge line may leave ``dispatch_id`` out; a missing commit counts (decision 7).
_GATE = (*_COMMON, *_MODEL, "commit_sha")
_LIFECYCLE = ("dispatch_id", *_COMMON, *_MODEL)

REQUIRED_FIELDS = {
    (DISPATCH_STARTED_EVENT_TYPE, LIFECYCLE_SCHEMA_VERSION): (
        *_LIFECYCLE, "base_sha", "requested_by", "requested_by_account", "requested_target"),
    (DISPATCH_FINISHED_EVENT_TYPE, LIFECYCLE_SCHEMA_VERSION): (*_LIFECYCLE, "model_source", "pushed"),
    (REPORT_INGESTED_EVENT_TYPE, LIFECYCLE_SCHEMA_VERSION): _LIFECYCLE,
    **{(event, CURRENT_SCHEMA_VERSION): _GATE for event in WRITER_SHA_EVENT_TYPES},
    (MERGE_EVENT_TYPE, CURRENT_SCHEMA_VERSION): (*_COMMON, "merge_sha"),
}
# Fields of which one group is enough; with none complete, the last group's gaps are named.
ONE_OF_FIELDS = {
    (DISPATCH_FINISHED_EVENT_TYPE, LIFECYCLE_SCHEMA_VERSION): (
        (("no_push",), ("head_sha",)),
        (("events_unavailable",), ("events_count", "events_sha256"))),
}


def _filled(name: str, value) -> bool:
    """Positive evidence only: absent, blank, ``unknown`` or a wrong type is not filled."""
    if name == "pushed" and isinstance(value, bool):
        return True
    if name == "events_count":
        return isinstance(value, int) and not isinstance(value, bool) and value >= 0
    if not isinstance(value, str) or value.strip().lower() in ("", UNKNOWN):
        return False
    text = value.strip()
    if name == "track_id" and text.startswith(NO_TRACK_PREFIX):
        return text == NO_TRACK_PREFIX + NONE_GIVEN
    return True


def incomplete_fields(line: dict) -> list:
    """The names of the fields of *line* that are not filled; ``[]`` for a line the table does not cover."""
    event, version = line.get("event_type"), line.get("schema_version")
    if not isinstance(event, str) or not isinstance(version, int) or isinstance(version, bool):
        return []
    required = REQUIRED_FIELDS.get((event, version))
    if required is None:
        return []
    names = [name for name in required if not _filled(name, line.get(name))]
    for groups in ONE_OF_FIELDS.get((event, version), ()):
        if not any(all(_filled(n, line.get(n)) for n in group) for group in groups):
            names += [n for n in groups[-1] if not _filled(n, line.get(n))]
    if "model" in required and line.get("model_unresolved") not in (None, False):
        names.append("model_unresolved")
    return names
