# event-streams

Persists provider events as NDJSON streams, validating CanonicalEvent objects at append time. Streams are separated by terminal or run and rotate into dispatch archives at dispatch boundaries or size limits.

Background: [event stream lifecycle](../operations/EVENT_STREAMS.md), [receipt archive linkage](../core/11_RECEIPT_FORMAT.md).

## Failure it prevents

A provider event with a wrong shape (an unknown `schema_version`, a negative token count) would land in the audit stream and corrupt every later reader of cost and activity. `CanonicalEvent.validate_shape` raises `EventShapeError` before the append, and `EventStore.append` writes each event as one NDJSON line under an exclusive lock so a reader never sees a partial line. When a new dispatch's first event arrives and the live file still holds the previous dispatch, the old events are archived first, so one dispatch's events are not read as another's. No catalogue row yet.

## Entry points

[`scripts/lib/event_store.py::EventStore.append`](../../scripts/lib/event_store.py), [`scripts/lib/canonical_event.py::CanonicalEvent.validate_shape`](../../scripts/lib/canonical_event.py).

## Tests

[tests/test_event_store.py](../../tests/test_event_store.py), [tests/test_canonical_event.py](../../tests/test_canonical_event.py).

## Decisions

[ADR-016](../governance/decisions/ADR-016-unified-event-shape.md), [ADR-081](../governance/decisions/ADR-081-levenscyclus-van-het-eventarchief.md).

## Flag

—
