#!/usr/bin/env python3
"""Compare the fields a T0 reads at its start with their source; read-only.

The fields, their writers and their readers are in docs/operations/STATE_FIELDS.md. Each comparison answers ``true``,
``untrue``, ``moved`` (the source changed after the build read it, so the difference proves nothing) or ``not_measured``
with a code. A source that is absent, empty, unreadable or corrupt is ``not_measured``, never ``true``. Every read takes the project and the state dir together (ADR-007). The output holds field names, counts,
times and codes: no content of a store, no path, no exception text.

Exit codes: 0 no field is untrue or not measured, 1 at least one is untrue, 3 nothing untrue and at least one not measured (a learning
step counts too), 2 the arguments are refused.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import logging
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from functools import cached_property
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
from state_truth import RESULTS  # noqa: E402
from vnx_ids import PROJECT_ID_RE  # noqa: E402
from vnx_paths import project_id_from_state_dir  # noqa: E402

TRUE, UNTRUE, MOVED, NOT_MEASURED = RESULTS
RUNTIME_DB, QUALITY_DB, LEDGER = "runtime_coordination.db", "quality_intelligence.db", "t0_receipts.ndjson"
DAY, STALE_STAGED = timedelta(hours=24), timedelta(minutes=30)  # the limits of build_t0_state.py
WORDS = frozenset({"ok", "stale", "fail"})  # the only text of a store that may be shown
DB_CODES = (("no such table", "source_table_absent"), ("no such column", "source_column_absent"),
            ("locked", "source_locked"), ("unable to open", "source_unreadable"))


class NotMeasured(Exception):
    """This field or step has no measurement; the message is the code."""


class Untrue(Exception):
    """``(code, recorded, source)`` of a field that is wrong for another reason than a plain difference."""


def code_of(exc: Exception) -> str:
    """The code of a failed read. The text of the exception can hold a path or content, so it never leaves here."""
    if isinstance(exc, (NotMeasured, OSError)):
        return str(exc) if isinstance(exc, NotMeasured) else "source_absent" if isinstance(exc, FileNotFoundError) else "source_unreadable"
    if isinstance(exc, sqlite3.Error):
        return next((code for part, code in DB_CODES if part in str(exc)), "source_corrupt")
    return "source_corrupt" if isinstance(exc, (ValueError, RecursionError, KeyError, TypeError)) else "read_failed"


def need(good: Any, code: str) -> None:
    if not good:
        raise NotMeasured(code)


def parse_ts(value: Any) -> Optional[datetime]:
    try:
        stamp = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    return stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp.astimezone(timezone.utc)


def read_text(path: Path) -> str:
    text = path.read_bytes().decode("utf-8")
    need(text.strip(), "source_empty")
    return text


def read_object(path: Path) -> Dict[str, Any]:
    data = json.loads(read_text(path))
    need(isinstance(data, dict), "source_corrupt")
    need(data, "source_empty")
    return data


def read_lines(path: Path) -> Iterator[Dict[str, Any]]:
    """Each object of an NDJSON file. A last line without a newline is a writer at work; any other bad line is corrupt."""
    seen = False
    with path.open("rb") as handle:
        for raw in handle:
            if raw.strip() and raw.endswith(b"\n"):
                record, seen = json.loads(raw), True
                need(isinstance(record, dict), "source_corrupt")
                yield record
    need(seen, "source_empty")


def rows_of(data: Any) -> List[Any]:
    need(isinstance(data, list) and all(isinstance(one, (dict, Path)) for one in data), "source_corrupt")
    need(data, "source_empty")
    return data


class Store:
    """One state dir of one project. A method named after a field returns what the source says, for ``COMPARISONS``."""

    def __init__(self, state_dir: Path, project_id: str):
        self.dir, self.project_id, self._records, self._checked = state_dir, project_id, {}, {}
        self.unwritten: set = set()  # fields that differ because of something no write shows
        self.health, self.pending = state_dir.parent / "health", state_dir.parent / "dispatches" / "pending"

    def changed_after_read(self, field: str) -> bool:
        """Whether a source of ``field`` changed after the build read it. The build stamps its time at the end, so its
        seconds count too; not for the database, which every build writes itself."""
        if field in self.unwritten:
            return True
        name, source = field.split(".")[0], COMPARISONS[field][0]
        since = self.built_at(name).timestamp()
        if source != RUNTIME_DB:
            took = self.record(name).get("last_rebuild_seconds" if name == "t0_index" else "_build_seconds")
            since -= took if type(took) in (int, float) and 0 <= took < 3600 else 0
        times = [(self.dir / source).stat().st_mtime]
        for pattern in (*ALSO_OPENED.get(field, ()), f"{source}-wal"):
            for path in self.dir.glob(pattern):
                with contextlib.suppress(FileNotFoundError):  # gone meanwhile: the time of its folder still counts
                    times.append(path.stat().st_mtime)
        return max(times) > since

    def record(self, name: str) -> Dict[str, Any]:
        if name not in self._records:
            try:
                self._records[name] = read_object(self.dir / f"{name}.json")
            except Exception as exc:  # vnx-silent-except: raised again with the code of this side
                raise NotMeasured(code_of(exc).replace("source_", "record_")) from None
        return self._records[name]

    def built_at(self, name: str = "t0_index") -> datetime:
        stamp = parse_ts(self.record(name).get("timestamp" if name == "t0_index" else "generated_at"))
        need(stamp, "record_without_time")
        return stamp

    @cached_property
    def receipts(self) -> List[Dict[str, Any]]:
        from open_outcomes import _without_heavy_fields
        return [_without_heavy_fields(one) for one in read_lines(self.dir / LEDGER)]

    def own_receipts(self) -> List[Dict[str, Any]]:
        from receipt_outcome import is_foreign_project
        return [one for one in self.receipts if not is_foreign_project(one, self.project_id)]

    def query(self, db: str, sql: str, args: Tuple[Any, ...] = ()) -> List[tuple]:
        """Rows of ``sql`` over a database opened with ``mode=ro``.

        A read-only connection still makes ``-wal`` and ``-shm`` beside a database in WAL mode. Without a write-ahead log
        to read it is therefore opened ``immutable``, and a file that changed meanwhile is not measured."""
        def look() -> Tuple[int, int, bool]:
            found, log = path.stat(), self.dir / f"{db}-wal"
            return found.st_mtime_ns, found.st_size, log.exists() and log.stat().st_size > 0
        path = self.dir / db
        before = look()
        need(before[1], "source_empty")
        need(not before[2] or (self.dir / f"{db}-shm").exists(), "source_log_without_index")
        mode = "?mode=ro" if before[2] else "?mode=ro&immutable=1"
        with contextlib.closing(sqlite3.connect(path.absolute().as_uri() + mode, uri=True, timeout=2)) as conn:
            if self._checked.get(db) != before:
                need(conn.execute("PRAGMA quick_check(1)").fetchone() == ("ok",), "source_corrupt")
                self._checked[db] = before
            rows = conn.execute(sql, args).fetchall()
        need(before[2] or look() == before, "source_changed_while_read")
        return rows

    def count(self, db: str, table: str, where: str = "1", args: Tuple[Any, ...] = (), newest: str = "NULL",
              scope: str = "project_id = ?") -> Tuple[int, Any]:
        """Count and newest time of the rows of this project; a table without any row of any project is an empty source."""
        sql = f"SELECT (SELECT COUNT(*) FROM {table}), COUNT(*), MAX({newest}) FROM {table} WHERE {scope} AND ({where})"
        everything, own, last = self.query(db, sql, (self.project_id, *args))[0]
        need(everything, "source_empty")
        return own, last

    def queue_pending(self, _recorded: Any) -> int:
        return len({one.stem if one.is_file() else one.name for one in rows_of([*self.pending.iterdir()])
                    if (one.is_file() and one.suffix == ".md") or (one / "dispatch-spec.json").is_file()})

    def open_items(self, *severity: str) -> int:
        return sum(one.get("status") == "open" and one.get("project_id") in (None, "", self.project_id)
                   and (not severity or one.get("severity") in severity)
                   for one in rows_of(read_object(self.dir / "open_items.json").get("items")))

    def in_flight(self) -> int:
        from coordination_db import IN_FLIGHT_DISPATCH_STATES as states
        return self.count(RUNTIME_DB, "dispatches", f"state IN ({','.join('?' * len(states))})", (*sorted(states),))[0]

    def live_work(self, recorded: Any) -> Any:
        need(isinstance(recorded, dict) and all(type(one) is int for one in recorded.values()), "record_corrupt")
        return recorded if sum(recorded.values()) == (truth := self.in_flight()) else truth

    def pr_chains(self, recorded: Any) -> Dict[str, int]:
        import pr_carry
        rows_of([*(self.dir / "pr_carry").iterdir()])
        state = self.record("t0_state")
        measured = (state.get("pr_chains") or {}).get("prs_measured") is True
        open_prs = {row["number"] for row in state["pr_queue"]["open_prs"]} if measured else None
        counts = pr_carry.waiting_chains(self.dir, self.project_id, open_prs)["counts"]
        need(pr_carry.UNREADABLE not in counts, "source_corrupt")
        if recorded != counts and self.only_died(recorded, counts, open_prs):
            self.unwritten.add("t0_index.pr_chains.counts")
        return counts

    def only_died(self, recorded: Any, counts: Dict[str, int], open_prs: Optional[set]) -> bool:
        """Whether the only difference is ``running`` chains that died since. One of a closed PR then leaves the list."""
        import pr_carry
        if not isinstance(recorded, dict) or not all(type(one) is int for one in recorded.values()):
            return False
        change = {key: counts.get(key, 0) - recorded.get(key, 0) for key in {*recorded, *counts}}
        lost, dead = -change.pop("running", 0), [change.pop("died", 0), change.pop("unknown", 0)]
        if lost <= 0 or any(change.values()) or min(dead) < 0 or sum(dead) > lost:
            return False
        every = pr_carry.waiting_chains(self.dir, self.project_id, None)["counts"] if sum(dead) < lost else counts
        return lost - sum(dead) <= sum(every.get(word, 0) - counts.get(word, 0) for word in ("died", "unknown"))

    def stale_staged(self, recorded: Any) -> int:
        known, limit = {one.get("dispatch_id") for one in self.receipts}, (self.built_at() - STALE_STAGED).timestamp()
        specs = [one / "dispatch-spec.json" for one in rows_of([*self.pending.iterdir()]) if one.name not in known]
        most = sum(one.is_file() and one.stat().st_mtime <= limit for one in specs)
        # The builder leaves a bundle with a worktree out, and that needs the checkout: fewer than this proves nothing.
        need(type(recorded) is not int or recorded >= most, "worktrees_not_visible")
        return most

    def recent_receipts(self, recorded: Any) -> Any:
        from receipt_outcome import BOOKKEEPING_EVENT_TYPES, noise_reason, summarize
        last = {str(one.get("dispatch_id") or "").strip(): one.get("timestamp") for one in self.receipts
                if one.get("event_type") not in BOOKKEEPING_EVENT_TYPES and noise_reason(one, self.project_id) is None}
        rows = [(last[one["dispatch_id"]], one["dispatch_id"], one["status"])
                for one in summarize(self.receipts, project_id=self.project_id)["outcomes"] if one["dispatch_id"] in last]
        rows.sort(key=lambda row: (parse_ts(row[0]) or datetime.min.replace(tzinfo=timezone.utc), str(row[0] or "")), reverse=True)
        need(isinstance(recorded, list) and all(isinstance(one, dict) for one in recorded), "record_corrupt")
        shown = [(one.get("timestamp"), one.get("dispatch_id"), one.get("status")) for one in recorded]
        return recorded if shown == rows[:3] else rows[0][0] if rows else None

    def open_outcomes(self, recorded: Any) -> int:
        import open_outcomes
        need(self.receipts and list(read_lines(self.dir / open_outcomes.DECISION_LOG_NAME)), "source_empty")  # its reader skips a bad line
        found = open_outcomes.build_open_outcomes(self.dir, project_id=self.project_id, limit=None)
        need(found.get("available") is True, "source_unreadable")
        if found["total"] != recorded:  # an active dispatch also passes its limit without a write: ask the time of the build
            then = open_outcomes.build_open_outcomes(self.dir, project_id=self.project_id, limit=None, now=self.built_at())
            if then.get("available") is True and then["total"] == recorded:
                return recorded
        if found["readings_left_out"] and recorded != found["total"]:
            raise Untrue("counts_plan_readings", recorded, found["total"])
        return found["total"]

    def beacons(self, recorded: Any) -> str:
        from beacon_register import expected_component_names, parked_component_names
        from health_beacon import beacon_summary
        rows_of([*self.health.iterdir()])
        known = {"expected": expected_component_names(), "parked": parked_component_names()}
        found = beacon_summary(self.health.parent, **known)
        need(not found["counts"].get("corrupt"), "source_corrupt")
        if found["overall"] != recorded:  # a beacon also gets old without a write: ask the time of the build too
            then = beacon_summary(self.health.parent, **known, now=self.built_at().timestamp())
            return recorded if then["overall"] == recorded and not then["counts"].get("corrupt") else found["overall"]
        return recorded

    def autoclose(self, _recorded: Any) -> bool:
        summary = read_object(self.dir / "reconcile_summary.json")
        counts, gh, ended = summary["counts"], summary["evidence_source_health"]["gh"], parse_ts(summary["finished_at"])
        need(ended and all(type(counts[name]) is int for name in ("nominated", "closed", "unverified")), "source_corrupt")
        return gh != "ok" or (counts["unverified"] > 0 and counts["nominated"] > counts["closed"]) or self.built_at() - ended > DAY

    def contract_invalid(self, since: datetime) -> int:
        from contract_invalid_window import contract_invalid_effective_timestamp as at, is_contract_invalid
        stamps = [parse_ts(at(one)) for one in self.own_receipts() if is_contract_invalid(one)]
        return sum(one is not None and one >= since for one in stamps)

    def lifecycle(self, _recorded: Any) -> Dict[str, int]:
        counts = read_object(self.health / "lifecycle_count.json")["details"]["counts"]
        need(isinstance(counts, dict) and counts, "source_corrupt")
        return counts

    def review_silence(self, recorded: Any) -> Any:
        import review_rounds
        import review_silence
        shown = re.search(r"\b(\d+) builds?\b", str(recorded))
        need(shown and not str(recorded).startswith("reviews: unmeasured"), "recorded_as_unmeasured")
        path = review_rounds.ledger_path(self.dir / "review_gates")
        rounds = review_rounds.parse_ledger(path, read_text(path))  # its own read_ledger makes a lock file
        times = [parse_ts(one.recorded_at) for one in rounds.lines if one.project_id in ("", self.project_id)
                 and "ci_gate" not in (one.seat, one.reviewer) and not one.reanchored_from]
        need(self.receipts and not rounds.bad and None not in times, "source_corrupt")
        builds, damaged, _whole = review_silence._builds(self.dir / LEDGER, self.project_id, max(times, default=None))
        need(not damaged, "source_corrupt")
        return recorded if int(shown[1]) == builds else builds

    def inbox(self, _recorded: Any) -> int:
        import operator_queue
        read_text(self.dir / operator_queue.LEDGER_FILENAME)
        state = operator_queue.read_state(self.project_id, state_dir=self.dir)
        need(state["status"] == "ok", "source_corrupt")
        return sum(one["state"] == "open" for one in state["points"].values())

    def setup(self, recorded: Any) -> Any:
        import setup_steps
        read_text(self.dir / setup_steps.LEDGER)
        try:
            last = {one.step: one.state for one in setup_steps.read_rows(self.dir, self.project_id)}
        except setup_steps.SetupRefused:
            raise NotMeasured("source_corrupt") from None
        shown = re.match(r"setup: (\d+) open step|$", str(recorded))
        need(shown, "recorded_as_unmeasured")
        return recorded if int(shown[1] or 0) == (truth := sum(state != "done" for state in last.values())) else truth

    def permissions(self, _recorded: Any) -> int:
        import permission_chain as chain
        import steering_proposal_store as steering
        read_text(self.dir / steering.DECISIONS_FILENAME)
        state = steering._replay(steering._read_records(self.dir))  # proposals() takes the lock and rewrites the projection
        return sum(one["project_id"] == self.project_id and one["status"] in chain.OPEN_STATUS
                   and one["artefact_soort"] in chain.CHAIN_KINDS for one in state.values())

    def completed(self, _recorded: Any) -> int:
        from completion_reading import COMPLETION_TYPES
        built = self.built_at("t0_state")
        times = [parse_ts(one.get("timestamp")) for one in self.own_receipts()
                 if (one.get("event_type") or one.get("event")) in COMPLETION_TYPES | {"quality_gate_verification"}]
        return sum(one is not None and built - timedelta(hours=1) <= one <= built for one in times)

    def dream(self, _recorded: Any) -> int:
        from dream_liveness import read_reviews
        rows_of([*(self.dir / "dream").iterdir()])
        found = read_reviews(self.dir.parent, self.project_id, events=[])
        need(found["available"] is True and not found["unreadable_count"], "source_corrupt")
        return found["pending_count"]

    def memory(self, _recorded: Any) -> int:
        import memory_ledger
        read_text(self.dir / memory_ledger.LEDGER_FILE)
        records, _torn, bad = memory_ledger.read_ledger(self.dir / memory_ledger.LEDGER_FILE)
        need(not bad, "source_corrupt")
        last = {(one["source"], one["note"]): one["event"] for one in records
                if one["event"] in memory_ledger._STATE_EVENTS and one["project_id"] == self.project_id}
        return sum(event != "removed" for event in last.values())


#: field -> (its source, what the source says); a function that compares more than one value returns the recorded one when it holds.
COMPARISONS = {
    "t0_index.timestamp": ("t0_state.json", lambda s, r: s.record("t0_state").get("generated_at")),
    "t0_index.queue.pending": ("../dispatches/pending", Store.queue_pending),
    "t0_index.queue.blocking_open_items": ("open_items.json", lambda s, r: s.open_items("blocker")),
    "t0_index.live_work.counts": (RUNTIME_DB, Store.live_work),
    "t0_index.pr_chains.counts": ("pr_carry", Store.pr_chains),
    "t0_index.stale_staged.count": ("../dispatches/pending", Store.stale_staged),
    "t0_index.recent_receipts": (LEDGER, Store.recent_receipts),
    "t0_index.open_outcomes.total": (LEDGER, Store.open_outcomes),
    "t0_index.health.db_initialized": (RUNTIME_DB, lambda s, r: bool(s.query(
        RUNTIME_DB, "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'terminal_leases'"))),
    "t0_index.health.beacon_health.overall": ("../health", Store.beacons),
    "t0_index.track_freshness.tracks": (RUNTIME_DB, lambda s, r: s.count(RUNTIME_DB, "tracks")[0]),
    "t0_index.track_freshness.autoclose_degraded": ("reconcile_summary.json", Store.autoclose),
    "t0_index.contract_invalid.last_24h": (LEDGER, lambda s, r: s.contract_invalid(s.built_at() - DAY)),
    "t0_index.lifecycle.counts": ("../health/lifecycle_count.json", Store.lifecycle),
    "t0_index.review_silence.line": (LEDGER, Store.review_silence),
    "t0_index.operator_inbox.open_total": ("operator_queue.ndjson", Store.inbox),
    "t0_index.setup_steps.line": ("setup_steps.ndjson", Store.setup),
    "t0_index.permission_proposals.total": ("steering_proposal_decisions.ndjson", Store.permissions),
    "t0_state.open_items.open_count": ("open_items.json", lambda s, r: s.open_items()),
    "t0_state.queues.conflict_count": ("../dispatches/conflicts", lambda s, r: sum(
        one.is_file() and one.suffix == ".md" for one in rows_of([*(s.dir.parent / "dispatches" / "conflicts").iterdir()]))),
    "t0_state.queues.completed_last_hour": (LEDGER, Store.completed),
    "t0_state.quality_digest.total_items": ("t0_quality_digest.json", lambda s, r: read_object(
        s.dir / "t0_quality_digest.json")["summary"]["total_recommendations"]),
    "t0_state.dream_reviews.pending_count": ("dream", Store.dream),
    "t0_state.memory_ledger.notes": ("memory_ledger.ndjson", Store.memory),
}

BUNDLES = ("../dispatches/pending/*", "../dispatches/pending/*/dispatch-spec.json")
#: field -> every file, folder and pattern its comparison opens beside its source, from the state dir. A folder counts
#: with its own time: a removed file only shows there.
ALSO_OPENED = {
    "t0_index.queue.pending": BUNDLES,
    "t0_index.stale_staged.count": (*BUNDLES, LEDGER),
    "t0_index.pr_chains.counts": ("pr_carry/*.json",),
    "t0_index.open_outcomes.total": (
        "t0_decision_log.jsonl", "../dispatches/active", "../dispatches/active/*", "../dispatches/active/*/manifest.json",
        "../dispatches/rejected", "../dispatches/rejected/*", "../dispatches/rejected/*/*",
        "../dispatches/rejected/*/*/manifest.json", "../dispatches/abandoned", "../dispatches/abandoned/*",
        "../receipts/processed", "../receipts/processed/*.json", "review_gates/obligations",
        "review_gates/obligations/*.json", "dispatch_end/*", "dispatch_end/*/*.spawn.json",
        "dispatch_worktree_claims/*.occupancy"),
    "t0_index.health.beacon_health.overall": ("../health/*.json", "../state/health", "../state/health/daily_metrics.json"),
    "t0_index.review_silence.line": ("review_gates/rounds.ndjson",),
    "t0_state.dream_reviews.pending_count": ("dream/*-pending-review.json",),
}

#: (route, step, table or file, filter, time column), in the order of the route.
LEARNING = (
    ("suggestions", "captured", "improvement_suggestions", "1", "created_at"),
    ("suggestions", "proposed", "antipatterns", "pattern_type = 'suggestion'", "last_seen"),
    ("suggestions", "decided", "improvement_suggestions", "status IS NOT NULL AND status NOT IN ('', 'new')", "acted_on_at"),
    ("rules", "captured", "prevention_rules", "1", "created_at"),
    ("rules", "proposed", "pending_rules.json", "", "created_at"),
    ("rules", "decided", "prevention_rule_decisions.ndjson", "", "decided_at"),
    ("rules", "used", "pattern_activation", "active = 1", "activated_at"),
    ("patterns", "captured", "success_patterns", "1", "first_seen"),
    ("patterns", "proposed", "dispatch_pattern_offered", "1", "offered_at"),
    ("patterns", "used", "pattern_injection_outcome", "used = 1", "created_at"),
    ("patterns", "effect", "confidence_events", "1", "occurred_at"),
)


def _value(store: Store, field: str) -> Any:
    name, *path = field.split(".")
    value: Any = store.record(name)
    for part in path:
        said = isinstance(value, dict) and (value.get("available") is False or value.get("status") in ("error", "unknown"))
        need(isinstance(value, dict) and part in value, "recorded_as_unmeasured" if said else "record_without_field")
        value = value[part]
    need(value is not None, "recorded_as_unmeasured")
    return value


def _shown(value: Any) -> Any:
    """Only a number, a known word or a time of a store may reach the output; counts per code are shown as their sum."""
    if isinstance(value, dict) and all(type(one) is int for one in value.values()):
        return sum(value.values())
    if value is None or isinstance(value, (bool, int)) or (isinstance(value, str) and value in WORDS):
        return value
    stamp = parse_ts(value)
    return stamp.isoformat() if stamp else "not_shown"


def compare(store: Store, field: str) -> Dict[str, Any]:
    truth_of = COMPARISONS[field][1]
    try:
        recorded = _value(store, field)
        truth = truth_of(store, recorded)
        if type(recorded) is type(truth) and recorded == truth:
            return {"field": field, "result": TRUE, "code": "match"}
        code = "mismatch"
    except Untrue as exc:
        code, recorded, truth = exc.args
    except Exception as exc:  # vnx-silent-except: returned as not_measured with its code
        return {"field": field, "result": NOT_MEASURED, "code": code_of(exc)}
    result = UNTRUE
    with contextlib.suppress(OSError, NotMeasured):
        if store.changed_after_read(field):
            result, code = MOVED, "source_changed_after_build"
    return {"field": field, "result": result, "code": code, "recorded": _shown(recorded), "source": _shown(truth)}


def learning_step(store: Store, route: str, step: str, source: str, where: str, time: str) -> Dict[str, Any]:
    path, code = store.dir / source, "counted"
    try:
        if "." not in source:
            scoped = store.query(QUALITY_DB, "SELECT 1 FROM pragma_table_info(?) WHERE name = 'project_id'", (source,))
            scope, code = ("project_id = ?", code) if scoped else ("? <> ''", "counted_without_project")
            count, newest = store.count(QUALITY_DB, source, where, newest=time, scope=scope)
        else:
            records = rows_of(list(read_lines(path)) if path.suffix == ".ndjson" else read_object(path).get("pending_rules"))
            own = [str(one.get(time) or "") for one in records if one.get("project_id") == store.project_id]
            count, newest = len(own), max(own, default=None)
        return {"route": route, "step": step, "count": count, "newest": _shown(newest or None), "code": code}
    except Exception as exc:  # vnx-silent-except: returned as not measured with its code
        return {"route": route, "step": step, "count": None, "newest": None, "code": code_of(exc)}


@contextlib.contextmanager
def quiet() -> Iterator[None]:
    """A reader of the fabric prints and logs what it cannot read, with paths and content: none of that leaves here."""
    before = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            yield
    finally:
        logging.disable(before)


def exit_code(results: List[str]) -> int:
    return 1 if UNTRUE in results else 3 if NOT_MEASURED in results else 0


def refusal(state_dir: Path, project_id: str) -> Optional[str]:
    """The code why this pair is refused, or None: an id that is none, or the state dir of another project (ADR-007)."""
    if not PROJECT_ID_RE.fullmatch(project_id):
        return "project_id_invalid"
    return None if project_id_from_state_dir(state_dir) in ("", project_id) else "state_dir_of_another_project"


def audit(state_dir: Path, project_id: str) -> Dict[str, Any]:
    store = Store(state_dir, project_id)
    with quiet():
        fields = [compare(store, field) for field in COMPARISONS]
        learning = [learning_step(store, *step) for step in LEARNING]
    results = [one["result"] for one in fields] + [NOT_MEASURED for one in learning if one["count"] is None]
    built = parse_ts(store._records.get("t0_index", {}).get("timestamp"))
    stops: Dict[str, Optional[str]] = dict.fromkeys(step[0] for step in LEARNING)  # the first step without a row, or unknown before it
    for one in reversed(learning):
        if not one["count"]:
            stops[one["route"]] = one["step"] if one["count"] == 0 else "unknown"
    return {"schema": "state_truth_audit/1", "project_id": project_id, "index_built_at": built and built.isoformat(),
            "exit": exit_code(results), "fields": fields, "learning": learning,
            "learning_stops_at": stops}


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Compare the fields a T0 reads at its start with their source; read-only.")
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if why := refusal(args.state_dir, args.project_id):
        print(f"refused: {why}", file=sys.stderr)
        return 2
    found = audit(args.state_dir, args.project_id)
    if args.json:
        print(json.dumps(found, indent=2))
        return found["exit"]
    print(f"project {found['project_id']}, index built at {found['index_built_at'] or 'unknown'}")
    for row in found["fields"]:
        values = f" recorded={row['recorded']} source={row['source']}" if "recorded" in row else ""
        print(f"{row['result']:<12} {row['field']} {row['code']}{values}")
    for row in found["learning"]:
        print(f"learning     {row['route']}.{row['step']} {row['code']} count={row['count']} newest={row['newest']}")
    for route, step in found["learning_stops_at"].items():
        print(f"learning     {route} stops at: {step or 'no step'}")
    return found["exit"]


if __name__ == "__main__":
    sys.exit(main())
