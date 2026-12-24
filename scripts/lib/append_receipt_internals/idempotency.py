"""Idempotency cache, lock-file paths, and key computation for receipt appends."""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .common import (
    AppendReceiptError,
    AppendResult,
    EXIT_IO_ERROR,
    EXIT_LOCK_ERROR,
    _emit,
    facade,
)
from .outcome_identity import (
    compute_outcome_id,
    has_outcome_identity,
    lifecycle_identity_fields,
    load_outcome_index,
    record_outcome,
    resolve_outcome_booking,
    write_outcome_index,
    _outcome_index_path_for,
)
from .lifecycle import check_end_line, verify_final_end_line
from ndjson_io import TORN_TAIL_CLOSED

_log = logging.getLogger(__name__)

IDEMPOTENCY_FIELDS = (
    "dispatch_id",
    "task_id",
    "pr_number",  # prevents review_gate_request fan-out collision per gate
    "gate",       # multiple gates per dispatch_id must not collide
    "terminal",
    "event_type",
    "event",
    "report_path",
    "source",
    "file",
    "trigger",
    "section",
    # "hetzelfde" for a receipt is: same identity fields above AND the same
    # outcome at the same commit — not merely the same identity fields.
    # Without these two, a review_gate_result receipt (gate_result_parser.py
    # record_result, since GE-4c-1 booked by gate_outcome.commit_gate_outcome:
    # no dispatch_id, report_path reused from the original request record
    # across reruns) collapses two genuinely different verdicts on the same
    # gate+PR into one digest: an
    # UNAVAILABLE booking (e.g. a provider outage) occupies the cache slot
    # and a later real PASS/FAIL for the exact same gate+PR is then dropped
    # as a "duplicate" — the valid verdict never lands, the unusable one does
    # (agent dispatch, 2026-09-04, OI raised against PR 1762's glm_gate/
    # kimi_gate booking sequence). "status" is present on virtually every
    # receipt shape and is cheap to include unconditionally: two calls that
    # really are the same repeated event always carry the same status too,
    # so this never breaks a genuine duplicate. "commit_sha" is the reviewed
    # head (ADR-045 point 4), stamped by the one review_gate_result emit site
    # (gate_recorder._emit_terminal_result_receipt, GE-1; the two
    # gate_result_parser emitters folded into it in GE-4c-1): the same PR at
    # two different commits is never the same result, and without it the two
    # collapse into one receipt.
    "status",
    "commit_sha",
)


# Hash-chain primitives live in scripts/lib/ndjson_hash_chain.py. Imported
# lazily inside the lock path so the flag-OFF append path takes on no
# import-time dependency.
_LIB_DIR = Path(__file__).resolve().parent.parent


_TORN_TAIL_WINDOW = 65536  # the chunk the closer reads backwards in; no size decides


def _parses_as_json_object(fragment: bytes) -> bool:
    """One complete JSON object: the closer's "the record stands" test (K-9c rule 1)."""
    try:
        return isinstance(json.loads(fragment.decode("utf-8")), dict)
    except (UnicodeDecodeError, ValueError):
        return False


def _close_a_torn_tail(receipt_path: Path) -> bool:
    """Start the next record on its own line when the ledger tail is torn.

    ADR-045 §3 (K-3c r2): a crash mid-append can leave a partial JSON fragment
    with no closing newline. Appending straight onto it glues the new record to
    the fragment, so the new record itself is unparseable — and a caller that
    trusted its own ``appended`` status would publish a loss no later recovery
    can see. This ledger is append-only: the fragment stays on disk
    byte-for-byte; ``TORN_TAIL_CLOSED`` and one ``\\n`` follow — debris, never
    corruption (K-9c rule 1). A COMPLETE record that only lacks its newline is
    not torn: it parses, so it stands and gets just the ``\\n``. The whole final
    fragment is judged, read back in chunks until the last ``\\n`` (K-9d rule 1).

    MUST be called while holding the append lock.
    """
    try:
        with receipt_path.open("rb") as reader:
            size = reader.seek(0, os.SEEK_END)
            if size == 0:
                return False
            reader.seek(-1, os.SEEK_END)
            if reader.read(1) == b"\n":
                return False
            fragment, end = b"", size
            while end > 0 and b"\n" not in fragment:
                start = max(0, end - _TORN_TAIL_WINDOW)
                fragment = os.pread(reader.fileno(), end - start, start) + fragment
                end = start
            fragment = fragment.rsplit(b"\n", 1)[-1]
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise AppendReceiptError(
            "receipt_tail_unreadable", EXIT_IO_ERROR,
            f"cannot read the ledger tail at {receipt_path}: {exc}") from exc
    stands = _parses_as_json_object(fragment)
    try:
        with receipt_path.open("ab") as writer:
            writer.write(b"\n" if stands else TORN_TAIL_CLOSED + b"\n")
            writer.flush()
            _fsync_receipt_append(writer, context=f"torn tail of {receipt_path}")
    except OSError as exc:
        raise AppendReceiptError(
            "receipt_tail_terminator_failed", EXIT_IO_ERROR,
            f"cannot terminate the torn tail at {receipt_path}: {exc}") from exc
    return True


@contextmanager
def _structured_config_logs():
    """Keep config warnings/errors visible through the receipt writer's JSON emitter."""
    def emit(record):
        if record.levelno < logging.WARNING:
            return False  # Routine fallback diagnostics must not change a caller's stderr.
        _emit("WARN" if record.levelname == "WARNING" else record.levelname,
              "receipt_config", message=record.getMessage(), logger=record.name)
        return False  # Already emitted; no plain-text handler may print it again.

    loggers = [logging.getLogger(name) for name in ("config_runtime", "config_registry", "config_global")]
    for logger in loggers:
        logger.addFilter(emit)
    try:
        yield
    finally:
        for logger in loggers:
            logger.removeFilter(emit)


# The refusals that hold for every line of the ledger, with the state each one names.
TAIL_REFUSALS = {"receipt_tail_ambiguous": "ambiguous", "receipt_tail_unreadable": "unreadable",
                 "receipt_tail_sealed": "sealed"}


def _last_hash_under_lock(receipt_path: Path) -> Optional[str]:
    """The ``prev_hash`` this append stamps, or None when it stays unchained (ADR-083)."""
    return _tail_and_link_under_lock(receipt_path)[1]


def mirror_link_under_lock(receipt_path: Path) -> Optional[str]:
    """:func:`_last_hash_under_lock` for the central mirror, which also refuses a broken seal (ADR-119).

    An unchained tail behind an epoch marker raises ``receipt_tail_sealed``. Before a line that
    chains a torn tail is closed. MUST be called while holding the append lock.
    """
    from ndjson_hash_chain import TAIL_UNCHAINED, carries_epoch_marker

    state, prev_hash = _tail_and_link_under_lock(receipt_path)
    if state == TAIL_UNCHAINED and carries_epoch_marker(receipt_path):
        raise AppendReceiptError("receipt_tail_sealed", EXIT_IO_ERROR,
                                 f"refusing to mirror into {receipt_path}: sealed, but its tail is unchained")
    if prev_hash is not None:
        _close_a_torn_tail(receipt_path)
    return prev_hash


def _tail_and_link_under_lock(receipt_path: Path) -> tuple[str, Optional[str]]:
    """``(tail state, prev_hash to stamp or None)`` of a ledger.

    The ledger's tail decides (``ndjson_hash_chain.read_ledger_tail``), then the variable.
    Links to the last parseable entry, past debris; ``GENESIS_HASH`` only for ``empty``.
    ``ambiguous`` refuses. MUST be called while holding the append lock.
    """
    import sys as _sys

    if str(_LIB_DIR) not in _sys.path:
        _sys.path.insert(0, str(_LIB_DIR))
    from ndjson_hash_chain import GENESIS_HASH, TAIL_AMBIGUOUS, append_chains, read_ledger_tail

    try:
        state, entry_hash = read_ledger_tail(receipt_path)
    except OSError as exc:
        raise AppendReceiptError(
            "receipt_tail_unreadable", EXIT_IO_ERROR,
            f"cannot read the ledger tail at {receipt_path}: {exc}") from exc
    if state == TAIL_AMBIGUOUS:
        raise AppendReceiptError(
            "receipt_tail_ambiguous", EXIT_IO_ERROR,
            f"refusing to append to {receipt_path}: over {_TORN_TAIL_WINDOW} bytes of tail debris "
            "before any parseable entry, so whether it chains is undecidable (ADR-083)")
    with _structured_config_logs():
        chains = append_chains(state, state_dir=receipt_path.parent)
    return state, (entry_hash or GENESIS_HASH) if chains else None


def _fsync_receipt_append(fh: Any, *, context: str) -> None:
    """Best-effort durability sync for the locked receipt write.

    ADR-035 §7.1: this is now the ONE code path that appends to
    ``t0_receipts.ndjson`` for both write paths, so the fsync-before-lock-
    release guarantee ``governance_emit.emit_dispatch_receipt`` (Path 1) used
    to make on its own inline write lives here instead of being lost in the
    consolidation. Lazy-imported so the flag-OFF hot path takes on no
    import-time dependency, matching ``_last_hash_under_lock`` above.
    """
    import sys as _sys

    if str(_LIB_DIR) not in _sys.path:
        _sys.path.insert(0, str(_LIB_DIR))
    from ndjson_io import fsync_fileno

    fsync_fileno(fh, context=context)


def _resolve_state_dir_env_first() -> Path:
    """Resolve ``VNX_STATE_DIR`` without spawning a git subprocess.

    The receipt-append write path must not depend on git. ``facade.ensure_env()``
    walks ``resolve_paths()`` -> ``_git_toplevel()`` and spawns
    ``git rev-parse --show-toplevel`` on every call, so booking a result
    receipt for a gate outcome used to fork a subprocess on every append
    (OI-1702/OI-1703 regression, dispatch 20260911-fix1836-subprocess-uit-schrijfpad).

    Resolution order is env-first: in a governed run the dispatcher has already
    exported ``VNX_STATE_DIR`` into the environment before the gate runner (and
    therefore the receipt writer) starts, so the env var is authoritative and
    sufficient — ``resolve_paths()`` itself already prefers it over the derived
    default (``vnx_paths.py``). Only a cold process that never ran the resolver
    falls back to the full ``ensure_env()`` bootstrap, which is pre-existing
    behaviour and not on the hot write path of a governed run.
    """
    env = (os.environ.get("VNX_STATE_DIR") or "").strip()
    if env:
        return Path(env).expanduser()
    return Path(facade.ensure_env()["VNX_STATE_DIR"])


def _resolve_receipts_file(receipts_file: Optional[str] = None) -> Path:
    if receipts_file:
        return Path(receipts_file).expanduser()
    return _resolve_state_dir_env_first() / "t0_receipts.ndjson"


def _lock_file_for(receipts_path: Path) -> Path:
    return receipts_path.parent / "append_receipt.lock"


# How often a bounded append tries a taken append lock again.
_LOCK_POLL_SEC = 0.05


def _flock_until(fd: int, deadline: float) -> bool:
    """``flock`` ``fd`` exclusively with ``LOCK_NB``, retried until the ``time.monotonic()`` value ``deadline``.

    ``True`` when held, ``False`` when it stayed taken. One try is always made,
    also at or past the deadline. Any other ``OSError`` is raised.
    """
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            time.sleep(min(_LOCK_POLL_SEC, left))


def _take_the_append_lock(lock_handle: Any, lock_path: Path, lock_deadline: Optional[float]) -> None:
    """Take the append lock exclusively: blocking without ``lock_deadline``, else until that ``time.monotonic()`` value.

    A lock still taken at the deadline raises ``AppendReceiptError`` with code
    ``lock_timeout``, before anything is written: a caller that holds a lock
    of its own (the cost-ledger replay holds ``provider_costs.lock``) never
    waits on this one longer than its own bound.
    """
    if lock_deadline is None:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
        return
    if not _flock_until(lock_handle.fileno(), lock_deadline):
        raise AppendReceiptError(
            "lock_timeout", EXIT_LOCK_ERROR,
            f"The append lock {lock_path} stayed taken until the deadline: the receipt was not written",
        )


def _cache_file_for(receipts_path: Path) -> Path:
    return receipts_path.parent / "receipt_idempotency_recent.ndjson"


def _compute_idempotency_key(receipt: Dict[str, Any], event_name: str) -> str:
    digest_fields: Dict[str, Any] = {}

    for field in IDEMPOTENCY_FIELDS:
        value = receipt.get(field)
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        digest_fields[field] = value

    if "event_type" not in digest_fields and "event" not in digest_fields:
        digest_fields["event_type"] = event_name

    # ADR-045 §3 (audit-spoor-kern K-1): the identity of a lifecycle line is
    # (project_id, dispatch_id, attempt). Those two extras are deliberately NOT
    # in IDEMPOTENCY_FIELDS for every receipt shape — adding them globally would
    # change the dedup key of shapes that already carry project_id. The ONE
    # helper that also scopes the durable outcome and correction keys decides
    # which shapes get them, so all three lifecycle types (start, end, report)
    # are scoped together and cannot drift apart. Without that, attempt 1 and
    # attempt 2 of one dispatch — or the same dispatch_id in two projects —
    # collapse onto one cache entry and the second line is silently skipped
    # before the durable index is ever consulted. The one-end-per-attempt
    # refusal itself is lifecycle.check_end_line's, not this cache's: a
    # conflicting second end is refused, not silently skipped.
    for lifecycle_field in lifecycle_identity_fields(receipt, event_name):
        value = receipt.get(lifecycle_field)
        if value is not None and str(value).strip():
            digest_fields[lifecycle_field] = value

    if (
        "dispatch_id" not in digest_fields
        and "task_id" not in digest_fields
        and "report_path" not in digest_fields
    ):
        ts = receipt.get("timestamp")
        if ts and str(ts).strip():
            digest_fields["timestamp"] = ts
        else:
            # No stable identifying field and no timestamp: use a content hash of the full receipt
            # so that two genuinely distinct receipts still get distinct idempotency keys instead
            # of collapsing to the same null/empty hash and silently dropping the second one.
            content_hash = hashlib.sha256(
                json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            digest_fields["_content_hash"] = content_hash

    if not digest_fields:
        digest_fields = receipt

    payload = json.dumps(digest_fields, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _load_cache(cache_file: Path, min_epoch: float) -> List[Dict[str, Any]]:
    if not cache_file.exists():
        return []

    entries: List[Dict[str, Any]] = []
    try:
        with cache_file.open("r", encoding="utf-8") as handle:
            for raw_line in handle:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    parsed = json.loads(line)
                except json.JSONDecodeError:
                    continue
                ts = float(parsed.get("ts", 0))
                key = str(parsed.get("key", "")).strip()
                if key and ts >= min_epoch:
                    entries.append({"ts": ts, "key": key})
    except OSError as exc:
        raise AppendReceiptError("cache_read_failed", EXIT_IO_ERROR, f"Failed to read idempotency cache: {exc}") from exc

    return entries


def _write_cache(cache_file: Path, entries: List[Dict[str, Any]], max_entries: int = 2048) -> None:
    entries = entries[-max_entries:]
    tmp_file = cache_file.with_name(f"{cache_file.name}.{os.getpid()}.tmp")

    try:
        with tmp_file.open("w", encoding="utf-8") as handle:
            for entry in entries:
                handle.write(json.dumps(entry, sort_keys=True, separators=(",", ":")))
                handle.write("\n")
        os.replace(tmp_file, cache_file)
    except OSError as exc:
        raise AppendReceiptError("cache_write_failed", EXIT_IO_ERROR, f"Failed to write idempotency cache: {exc}") from exc
    finally:
        try:
            if tmp_file.exists():
                tmp_file.unlink()
        except OSError:
            pass


def _remember_the_key(cache_path: Path, cache_entries: List[Dict[str, Any]], idempotency_key: str) -> None:
    """Add ``idempotency_key`` to the dedup cache after the receipt was appended, under the same append lock."""
    cache_entries.append({"ts": time.time(), "key": idempotency_key})
    try:
        _write_cache(cache_path, cache_entries)
    except Exception as exc:
        # Audit #3: the receipt is already durable (written above). A failed dedup-cache write
        # must NOT raise — raising would propagate as an error, the caller would retry, and
        # the retry would re-append the same receipt (a duplicate audit record). Log and
        # continue: worst case a rare future duplicate, never a lost receipt (the safe direction).
        _log.warning(
            "idempotency cache write failed after receipt append (key=%s): %s",
            idempotency_key, exc,
        )


def _freeze_then_run_pre_write_hook(
    receipt: Dict[str, Any],
    receipt_path: Path,
    pre_write_hook: Optional[Callable[[Dict[str, Any]], None]],
) -> None:
    """Freeze the event type, run the hook, then hold the line to that freeze.

    ADR-045 §3 (K-3c, OI-2470): the type is frozen BEFORE the hook, so a hook
    cannot decide whether the post-hook end-line guard runs at all by rewriting
    ``dispatch_finished`` into another type or the other way round.

    The hook's own side effects (recurrence counter, open-items store) do their
    own filesystem I/O. An OSError from there must not reach the caller's
    lock handler, which reports every OSError as "Failed to acquire append
    lock": that label sent the OI-1788 diagnosis after the lock path while the
    lock was held and the failing mkdir was the counter's.

    ADR-045 §3 (K-3b round 2): the hook rewrites derived fields; the FINAL line
    is checked against the intent afterwards, so what is persisted is what was
    frozen.
    """
    frozen_event_type = str(receipt.get("event_type") or receipt.get("event") or "").strip()
    if pre_write_hook is not None:
        try:
            pre_write_hook(receipt)
        except OSError as exc:
            raise AppendReceiptError(
                "pre_write_hook_failed", EXIT_IO_ERROR,
                f"Receipt pre-write hook failed (lock was held): {exc}",
            ) from exc
    verify_final_end_line(receipt, ledger_path=receipt_path, frozen_event_type=frozen_event_type)


def _write_receipt_under_lock(
    receipt: Dict[str, Any],
    receipt_path: Path,
    cache_path: Path,
    idempotency_key: str,
    cache_window_seconds: int,
    *,
    pre_write_hook: Optional[Callable[[Dict[str, Any]], None]] = None,
    lock_deadline: Optional[float] = None,
    post_write_hook: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> AppendResult:
    """Acquire the append lock and either write the receipt or skip as duplicate.

    ``lock_deadline``, a ``time.monotonic()`` value, bounds the wait for the
    lock (:func:`_take_the_append_lock`); without it the wait is unbounded.

    ``post_write_hook``, when given, runs INSIDE the same lock right after the
    receipt is durable, never on a duplicate. It receives the receipt as
    written. A bounded append records its central-mirror debt there
    (``payload._queue_the_mirror``): taking the lock a second time for that
    could time out after the receipt landed and lose the debt (OI-2250). The
    hook is responsible for its own failures; whatever it raises propagates.

    ``pre_write_hook``, when given, runs INSIDE the lock exactly once the
    idempotency check has confirmed this receipt is not a duplicate and WILL
    be physically written — never on a duplicate hit. It receives ``receipt``
    and may mutate it in place before the JSON line is serialized.

    ADR-035 §9 PR-4 fix-r1: this is the seam the receipt-v2 warning
    side-effect commit (``receipt_finalize.commit_receipt_v2_fields``) uses
    so that promoting a warning to an open item / incrementing its
    recurrence counter only happens for a receipt that actually lands in
    the ledger — a deduped receipt must never touch the open-items store or
    the counter.
    """
    lock_path = _lock_file_for(receipt_path)
    min_epoch = time.time() - max(1, int(cache_window_seconds))

    try:
        with lock_path.open("a+", encoding="utf-8") as lock_handle:
            _take_the_append_lock(lock_handle, lock_path, lock_deadline)

            # ADR-083: the tail decides whether this append chains. Read before the
            # closer and every side effect, so a refused append leaves the ledger as it was.
            prev_hash = _last_hash_under_lock(receipt_path)

            # A torn tail (a crash mid-append) would swallow this record: the
            # new line starts on its own line before anything is written.
            _close_a_torn_tail(receipt_path)

            cache_entries = _load_cache(cache_path, min_epoch)
            recent_keys = {entry["key"] for entry in cache_entries}

            if idempotency_key in recent_keys:
                # Do NOT rewrite the cache on a duplicate hit: rewriting would trim it to
                # max_entries=2048 and could evict in-window keys we still need for dedup.
                # The cache is already correct and fresh — just skip the append.
                return AppendResult(status="duplicate", receipts_file=receipt_path, idempotency_key=idempotency_key)

            # ADR-038: outcome identity + durable cross-window idempotency.
            # The check above is a fast, short-window (cache_window_seconds)
            # pre-filter keyed on IDEMPOTENCY_FIELDS — which includes route
            # fields (source, report_path, ...) that legitimately differ
            # between the two receipt-booking routes (the lane itself vs
            # report_to_receipt_converter) for the SAME outcome. This second
            # check is the durable backstop: it hashes ONLY the fields that
            # identify the outcome (dispatch_id, event_type, status,
            # commit_sha, gate, pr_number) against an on-disk index that
            # spans the whole ledger, not a 5-minute window. Every receipt
            # gets `outcome_id` stamped unconditionally (byte-identical
            # append path otherwise, per ADR-038); the durable dedup/
            # correction check itself only runs for receipts that carry a
            # real dispatch_id (has_outcome_identity) — see that function's
            # docstring for why a dispatch_id-less receipt is excluded from
            # enforcement rather than risk collapsing distinct events onto
            # one all-empty-fields outcome_id.
            receipt["outcome_id"] = compute_outcome_id(receipt)
            outcome_index_data: Optional[Dict[str, Any]] = None
            outcome_booking = None
            outcome_index_path = _outcome_index_path_for(receipt_path)
            if has_outcome_identity(receipt):
                try:
                    outcome_index_data = load_outcome_index(outcome_index_path)
                except Exception as exc:
                    # Fail-open, matching the cache-write posture below: a
                    # broken projection index must never block the durable
                    # receipt write. Worst case a rare future duplicate that
                    # this backstop would have caught, never a lost receipt.
                    _log.warning("outcome index read failed (dedup skipped, fail-open): %s", exc)
                    outcome_index_data = None
                if outcome_index_data is not None:
                    outcome_booking = resolve_outcome_booking(receipt, outcome_index_data)
                    if outcome_booking.is_duplicate:
                        return AppendResult(status="duplicate", receipts_file=receipt_path, idempotency_key=idempotency_key)
                    if outcome_booking.supersedes:
                        receipt["supersedes"] = outcome_booking.supersedes

            # ADR-045 §3 (audit-spoor-kern K-1): one end line per attempt. Runs
            # under the append lock, so two writers racing on the same
            # (project_id, dispatch_id, attempt) are serialised here and the
            # second sees the first's index entry or tail line. A refusal
            # (AppendReceiptError), not a duplicate-skip: a second end is a bug
            # or a replay, and silently dropping it would hide that.
            check_end_line(receipt, index_data=outcome_index_data, ledger_path=receipt_path)

            # ADR-045 §3 (K-3c): freeze the event type and hold the final line
            # to it across the pre-write hook (OI-2470, OI-2452 side effects).
            _freeze_then_run_pre_write_hook(receipt, receipt_path, pre_write_hook)

            # Stamped from the tail read above, same LOCK_EX: no fork. None: byte-for-byte as before.
            if prev_hash is not None:
                receipt["prev_hash"] = prev_hash

            try:
                with receipt_path.open("a", encoding="utf-8") as receipts_handle:
                    receipts_handle.write(json.dumps(receipt, separators=(",", ":"), sort_keys=False))
                    receipts_handle.write("\n")
                    receipts_handle.flush()
                    _fsync_receipt_append(
                        receipts_handle,
                        context=f"dispatch={receipt.get('dispatch_id', '')} idempotency_key={idempotency_key}",
                    )
            except OSError as exc:
                raise AppendReceiptError("receipt_write_failed", EXIT_IO_ERROR, f"Failed to append receipt: {exc}") from exc

            if outcome_index_data is not None and outcome_booking is not None:
                record_outcome(receipt, outcome_index_data, outcome_booking)
                try:
                    write_outcome_index(outcome_index_path, outcome_index_data)
                except Exception as exc:
                    # Same fail-open posture as the idempotency cache write below:
                    # the receipt is already durable. Worst case a rebuild is
                    # needed later (--rebuild replays the ledger and re-derives
                    # this index from scratch, ADR-005) — never a lost receipt.
                    _log.warning(
                        "outcome index write failed after receipt append (outcome_id=%s): %s",
                        outcome_booking.outcome_id, exc,
                    )

            _remember_the_key(cache_path, cache_entries, idempotency_key)

            if post_write_hook is not None:
                post_write_hook(receipt)

            return AppendResult(status="appended", receipts_file=receipt_path, idempotency_key=idempotency_key)
    except AppendReceiptError:
        raise
    except OSError as exc:
        raise AppendReceiptError("lock_failed", EXIT_LOCK_ERROR, f"Failed to acquire append lock: {exc}") from exc
