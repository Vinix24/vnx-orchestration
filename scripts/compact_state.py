#!/usr/bin/env python3
"""compact_state.py — VNX state file rotation and compaction.

Modes:
  intelligence_archive  Rotate t0_intelligence_archive.ndjson (skip <50MB, keep 7d)
  receipts              Cap t0_receipts.ndjson at 10000 records, archive overflow; per epoch when chained (ADR-119)
  open_items_digest     Evict open_items_digest.json entries with last_updated >30d
  all                   Run all three modes
"""
from __future__ import annotations

import argparse
import datetime
import fcntl
import gzip
import json
import os
import sys
import tempfile
import time
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR / "lib"))

from project_root import resolve_data_dir, resolve_project_id, resolve_project_root
import dispatch_lifecycle as lifecycle
import state_writer
from ndjson_hash_chain import (
    SEGMENT_EPOCH, TAIL_CHAINING, ChainedLedgerRefused, LedgerEpoch, LedgerSegment, _append_epoch_marker_locked,
    _ledger_locked, anchored_epochs, carries_epoch_marker, epoch_archive_path, epoch_binding_problems,
    epoch_marker_bytes, ledger_lock_path, read_ledger_tail, refuse_chained_locked, split_epochs,
)
from vnx_paths import project_id_from_state_dir, refuse_real_central_store_write_under_test_runner

INTELLIGENCE_ARCHIVE_MIN_MB = 50
INTELLIGENCE_ARCHIVE_KEEP_DAYS = 7
RECEIPTS_MAX_RECORDS = 10_000
OPEN_ITEMS_STALE_DAYS = 30


def _emit(level: str, code: str, **fields: object) -> None:
    payload: dict = {
        "level": level,
        "code": code,
        "timestamp": int(time.time()),
    }
    payload.update(fields)
    print(json.dumps(payload, separators=(",", ":"), sort_keys=True), file=sys.stderr)


def _archive_path(state_dir: Path, stem: str) -> Path:
    date_str = datetime.date.today().isoformat()
    return state_dir / "archive" / f"{stem}_{date_str}.ndjson.gz"


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _stage_bytes(directory: Path, content: bytes) -> Path:
    """Write content to a temp file in directory; return path without committing to final name.

    Caller must os.replace() the returned path to its final destination, or unlink() it on failure.
    Using a staging temp instead of writing directly to the archive path ensures the archive
    path only appears after a successful live-file write (see Finding 2).
    """
    directory.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp_archive_")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return Path(tmp)


def _cia_check_skip(live_file: Path, state_dir: Path) -> tuple[Path | None, str | None]:
    """Check pre-conditions for intelligence archive rotation.

    Returns (archive_file, None) to proceed or (None, skip_reason) to skip.
    A staging temp (.tmp_archive_*) does not count as an existing archive.
    """
    if not live_file.exists():
        _emit("INFO", "intelligence_archive_skip", reason="file_not_found", path=str(live_file))
        return None, "file_not_found"
    size_bytes = live_file.stat().st_size
    min_bytes = INTELLIGENCE_ARCHIVE_MIN_MB * 1024 * 1024
    if size_bytes < min_bytes:
        _emit(
            "INFO", "intelligence_archive_skip",
            reason="below_threshold_mb",
            size_mb=round(size_bytes / 1024 / 1024, 2),
            threshold_mb=INTELLIGENCE_ARCHIVE_MIN_MB,
        )
        return None, "below_threshold"
    archive_file = _archive_path(state_dir, "t0_intelligence_archive")
    if archive_file.exists():
        _emit("INFO", "intelligence_archive_skip", reason="archive_already_exists_today",
              archive=str(archive_file))
        return None, "already_exists"
    return archive_file, None


def _cia_partition_lines(lines: list[str], cutoff_ts: float) -> tuple[list[str], list[str]]:
    """Split NDJSON lines into keep (recent) and archive (old) lists by cutoff timestamp."""
    keep: list[str] = []
    archive: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            keep.append(line)
            continue
        try:
            record = json.loads(stripped)
            ts = record.get("timestamp")
            if ts is not None and float(ts) < cutoff_ts:
                archive.append(line)
            else:
                keep.append(line)
        except (json.JSONDecodeError, ValueError, TypeError):
            keep.append(line)
    return keep, archive


def _cia_write_atomic(live_file: Path, archive_file: Path, keep: list[str], archive: list[str]) -> int:
    """Two-phase write: stage archive → rewrite live → promote archive. Returns 0 on success.

    A partial failure leaves no committed archive path, allowing safe retry.
    """
    archive_tmp: Path | None = None
    try:
        archive_tmp = _stage_bytes(
            archive_file.parent, gzip.compress("".join(archive).encode("utf-8"))
        )
        _atomic_write_text(live_file, "".join(keep))
        os.replace(archive_tmp, archive_file)
        archive_tmp = None
    except OSError as exc:
        _emit("ERROR", "intelligence_archive_io_error", error=str(exc))
        return 1
    finally:
        if archive_tmp is not None:
            try:
                os.unlink(archive_tmp)
            except OSError:
                pass
    return 0


def compact_intelligence_archive(state_dir: Path, *, dry_run: bool = False) -> int:
    """Rotate t0_intelligence_archive.ndjson. Returns 0 on success, non-zero on error."""
    live_file = state_dir / "t0_intelligence_archive.ndjson"

    archive_file, skip_reason = _cia_check_skip(live_file, state_dir)
    if skip_reason is not None:
        return 0

    cutoff_ts = time.time() - INTELLIGENCE_ARCHIVE_KEEP_DAYS * 86400
    lines = live_file.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)

    keep, archive = _cia_partition_lines(lines, cutoff_ts)

    if not archive:
        _emit("INFO", "intelligence_archive_skip", reason="all_records_within_7d", total_lines=len(lines))
        return 0

    _emit(
        "INFO", "intelligence_archive_rotating",
        live_path=str(live_file), archive_path=str(archive_file),
        archive_lines=len(archive), keep_lines=len(keep), dry_run=dry_run,
    )

    if dry_run:
        return 0

    rc = _cia_write_atomic(live_file, archive_file, keep, archive)
    if rc != 0:
        return rc

    _emit(
        "INFO", "intelligence_archive_done",
        archive=str(archive_file), archive_lines=len(archive), live_lines=len(keep),
    )
    return 0


def _receipt_record(raw: str | bytes) -> dict | None:
    """One parsed NDJSON record, or ``None`` for a blank or unparseable line."""
    stripped = raw.strip()
    if not stripped:
        return None
    try:
        record = json.loads(stripped)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    return record if isinstance(record, dict) else None


def _partition_receipts(lines: list[str]) -> tuple[list[str], list[str], int]:
    """``(keep, archive, kept_unfinished_v3_starts)`` for an over-cap receipts file.

    An overflow line that is an unfinished ``v3`` start stays in the live file
    (K-6 follow-up, OI-2537): ``v3_in_flight`` reads only the live ledger, so a
    start moved into the archive would read as no in-flight attempt at all. The
    key and end rule are ``dispatch_lifecycle``'s own predicate, never a copy.
    Kept starts keep their original order and go before the newest
    ``RECEIPTS_MAX_RECORDS`` lines; every other overflow line is archived.
    """
    overflow, tail = lines[:-RECEIPTS_MAX_RECORDS], lines[-RECEIPTS_MAX_RECORDS:]
    finished = lifecycle.end_keys(
        record for record in map(_receipt_record, lines) if record is not None)
    kept: list[str] = []
    archive: list[str] = []
    for raw in overflow:
        record = _receipt_record(raw)
        if record is not None and lifecycle.is_unfinished_v3_start(record, finished):
            kept.append(raw)
        else:
            archive.append(raw)
    return kept + tail, archive, len(kept)


def _emit_receipts_rotation(*, live_file: Path, archive_file: Path, keep_lines: int,
                            archive_lines: int, kept_starts: int, dry_run: bool) -> None:
    """The one ``receipts_rotating`` event of a run, the same fields for dry and real."""
    _emit("INFO", "receipts_rotating", live_path=str(live_file),
          archive_path=str(archive_file), archive_lines=archive_lines,
          keep_lines=keep_lines, kept_unfinished_v3_starts=kept_starts, dry_run=dry_run)


def _receipts_refused(exc: ChainedLedgerRefused, *, dry_run: bool) -> int:
    """The rotation by lines never touches a chained ledger (ADR-083): the step counts as failed."""
    _emit("ERROR", "receipts_skip_chained_ledger", path=str(exc.ledger_path), tail_state=exc.state,
          adr="ADR-083", dry_run=dry_run, error=str(exc))
    return 1


def _compact_receipts_dry_run(live_file: Path, archive_file: Path) -> int:
    """Describe the rotation without writing; an over-cap chained ledger is refused here too."""
    try:
        with ledger_lock_path(live_file).open("a+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            lines = live_file.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
            if len(lines) > RECEIPTS_MAX_RECORDS:
                refuse_chained_locked(live_file)
    except ChainedLedgerRefused as exc:
        return _receipts_refused(exc, dry_run=True)
    if len(lines) <= RECEIPTS_MAX_RECORDS:
        _emit("INFO", "receipts_skip", reason="within_cap", line_count=len(lines), cap=RECEIPTS_MAX_RECORDS)
        return 0
    if archive_file.exists():
        _emit("INFO", "receipts_skip", reason="archive_already_exists_today", archive=str(archive_file))
        return 0
    keep, overflow, kept_starts = _partition_receipts(lines)
    _emit_receipts_rotation(live_file=live_file, archive_file=archive_file,
                            keep_lines=len(keep), archive_lines=len(overflow),
                            kept_starts=kept_starts, dry_run=True)
    return 0


class RotationStopped(RuntimeError):
    """A chained ledger may not rotate further; nothing was moved. ``fields`` go into the event."""
    def __init__(self, code: str, **fields: object) -> None:
        self.code, self.fields = code, fields
        super().__init__(code)


def _refuse_a_git_anchor(live_file: Path) -> None:
    """Stop when git holds an anchor for this ledger or does not say (ADR-034). It asks the checkout of this script,
    which must be that of the store's project, and it fetches: never call it with the append lock held."""
    try:
        from chain_origin_anchor import ledger_identity, read_git_anchors_for_identity
        root = resolve_project_root(__file__)
        ours = project_id_from_state_dir(root) or resolve_project_id(root)
        project_id = project_id_from_state_dir(live_file.parent) or os.environ.get("VNX_PROJECT_ID", "").strip()
        if project_id != ours:
            raise RuntimeError(f"the store is of project {project_id!r}, the checkout {root} of {ours!r}")
        anchors, answer = read_git_anchors_for_identity(
            root, ledger_identity(project_id, live_file, live_file.parent.parent))
        if answer.resolved is not True:
            raise RuntimeError(answer.error or f"{answer.ref} does not resolve in {root}")
    except Exception as exc:  # vnx-broad-except: whatever went wrong, not known is never "not anchored"
        raise RotationStopped("receipts_anchor_unknown", adr="ADR-034", error=repr(exc)) from exc
    if anchors:
        raise RotationStopped("receipts_anchored_ledger", adr="ADR-034", anchors=[a.key for a in anchors])


def _refuse_epoch(oldest: LedgerEpoch, marker: dict, ledger: bytes) -> None:
    """Stop unless the marker vouches for ``oldest`` and it holds no unfinished ``v3`` start."""
    if problems := epoch_binding_problems(oldest, marker):
        raise RotationStopped("receipts_epoch_not_bound", epoch=oldest.number, problems=problems)
    finished = lifecycle.end_keys(r for r in map(_receipt_record, ledger.split(b"\n")) if r is not None)
    held = [lifecycle.lifecycle_key(r) for r in map(_receipt_record, oldest.raw.split(b"\n"))
            if r is not None and lifecycle.is_unfinished_v3_start(r, finished)]
    if held:
        raise RotationStopped("receipts_epoch_held", epoch=oldest.number, unfinished_v3_starts=held)


def _fsync_folder(folder: Path) -> None:
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _put_bytes(path: Path, content: bytes) -> None:
    """Scratch file, fsync, rename."""
    staged = _stage_bytes(path.parent, content)
    try:
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)


def _archive_epoch(archive: Path, raw: bytes, *, dry_run: bool) -> None:
    """Put one epoch in its archive and read it back. An equal archive is that of a run that stopped
    before the live file; a different or unreadable one stops the rotation, and stays."""
    if not os.path.lexists(archive):
        if dry_run:
            return
        _put_bytes(archive, gzip.compress(raw))
    for folder in () if dry_run else (archive.parent, archive.parent.parent):
        _fsync_folder(folder)
    try:
        problem = "" if LedgerSegment(archive, SEGMENT_EPOCH).read() == raw else "other bytes"
    except OSError as exc:
        problem = f"cannot read it: {exc}"
    if problem:
        raise RotationStopped("receipts_archive_differs", archive=str(archive), error=problem)


def _rotate_epochs_locked(live_file: Path, *, dry_run: bool, git_asked: bool) -> int | None:
    """Open an epoch when the open one is full, then archive the oldest closed ones while the live file keeps
    ``RECEIPTS_MAX_RECORDS`` lines (ADR-119 decision 10). ``None``: ask git first, without the lock the caller holds."""
    ledger = live_file.read_bytes()
    epochs = split_epochs(ledger)
    if anchored_epochs(ledger):
        raise RotationStopped("receipts_anchored_ledger", adr="ADR-034")
    moved, opened = 0, epochs[-1].raw.count(b"\n") >= RECEIPTS_MAX_RECORDS
    due = opened or (len(epochs) > 1 and ledger.count(b"\n", len(epochs[0].raw)) >= RECEIPTS_MAX_RECORDS)
    if due and not git_asked:
        return None
    if opened:
        if epochs[-1].number is None:
            raise RotationStopped("receipts_epoch_not_bound", epoch=None, problems=["epoch_number_mismatch"])
        _emit("INFO", "receipts_epoch_opening", epoch=(number := epochs[-1].number + 1), dry_run=dry_run)
        if dry_run:
            ledger += epoch_marker_bytes(ledger, number)[1]
        else:
            _append_epoch_marker_locked(live_file, number)
            ledger = live_file.read_bytes()
        epochs = split_epochs(ledger)
    while len(epochs) > 1 and ledger.count(b"\n", len(epochs[0].raw)) >= RECEIPTS_MAX_RECORDS:
        oldest = epochs[0]
        _refuse_epoch(oldest, epochs[1].marker or {}, ledger)
        archive = epoch_archive_path(live_file, oldest.number)
        _emit("INFO", "receipts_epoch_archiving", epoch=oldest.number, archive=str(archive), dry_run=dry_run)
        _archive_epoch(archive, oldest.raw, dry_run=dry_run)
        ledger, epochs, moved = ledger[len(oldest.raw):], epochs[1:], moved + 1
        if not dry_run:
            _put_bytes(live_file, ledger)
            _fsync_folder(live_file.parent)
    if opened or moved:
        _emit("INFO", "receipts_epochs_done", epoch_opened=opened, epochs_archived=moved,
              live_lines=ledger.count(b"\n"), dry_run=dry_run)
    else:
        _emit("INFO", "receipts_skip", reason="within_cap", line_count=ledger.count(b"\n"), cap=RECEIPTS_MAX_RECORDS)
    return 0


def _chained_or_dry_run(live_file: Path, archive_file: Path, *, dry_run: bool) -> int | None:
    """Rotate a ledger that chains, or describe the rotation by lines; ``None``: that rotation must run. Chained
    lines after an unchained first one, without a marker, stay refused: the seal is the operator's step."""
    refuse_real_central_store_write_under_test_runner(live_file)
    try:
        for git_asked in (False, True):
            if git_asked:  # only when there is something to do, and between two holds of the lock
                _refuse_a_git_anchor(live_file)
            with _ledger_locked(live_file), live_file.open("rb") as handle:
                first = next((r for r in map(_receipt_record, handle) if r is not None), {})
                if read_ledger_tail(live_file)[0] != TAIL_CHAINING or not (
                        "prev_hash" in first or carries_epoch_marker(live_file)):
                    break
                if (done := _rotate_epochs_locked(live_file, dry_run=dry_run, git_asked=git_asked)) is not None:
                    return done
    except RotationStopped as exc:
        _emit("ERROR", exc.code, path=str(live_file), dry_run=dry_run, **exc.fields)
        return 1
    except OSError as exc:
        _emit("ERROR", "receipts_io_error", error=str(exc), dry_run=dry_run)
        return 1
    return _compact_receipts_dry_run(live_file, archive_file) if dry_run else None


def compact_receipts(state_dir: Path, *, dry_run: bool = False) -> int:
    """Cap t0_receipts.ndjson at 10000 lines, archive overflow. Returns 0 on success."""
    live_file = state_dir / "t0_receipts.ndjson"
    archive_file = _archive_path(state_dir, "t0_receipts")

    if not live_file.exists():
        _emit("INFO", "receipts_skip", reason="file_not_found", path=str(live_file))
        return 0

    if (done := _chained_or_dry_run(live_file, archive_file, dry_run=dry_run)) is not None:
        return done

    # Two-phase write: stage archive content to a temp path so the real archive path
    # only appears after the live-file rewrite succeeds.  A partial failure leaves no
    # committed archive, allowing safe retry.
    archive_tmp: Path | None = None
    plan: dict[str, object] = {}
    try:
        def _rewrite(current_content: bytes) -> bytes:
            nonlocal archive_tmp, plan
            current_lines = current_content.decode("utf-8", errors="replace").splitlines(keepends=True)
            if len(current_lines) <= RECEIPTS_MAX_RECORDS:
                plan = {
                    "action": "within_cap",
                    "line_count": len(current_lines),
                }
                return current_content

            # rewrite_locked's sentinel for t0_receipts.ndjson IS append_receipt.lock: held here.
            refuse_chained_locked(live_file)
            if archive_file.exists():
                plan = {
                    "action": "archive_exists",
                }
                return current_content

            current_keep, current_overflow, kept_starts = _partition_receipts(current_lines)
            archive_tmp = _stage_bytes(
                archive_file.parent,
                gzip.compress("".join(current_overflow).encode("utf-8")),
            )
            plan = {
                "action": "rotate",
                "keep": current_keep,
                "overflow": current_overflow,
                "kept_unfinished_v3_starts": kept_starts,
            }
            return "".join(current_keep).encode("utf-8")

        state_writer.rewrite_locked(live_file, _rewrite)
        if plan.get("action") == "within_cap":
            _emit("INFO", "receipts_skip", reason="within_cap", line_count=plan["line_count"], cap=RECEIPTS_MAX_RECORDS)
            return 0
        if plan.get("action") == "archive_exists":
            _emit("INFO", "receipts_skip", reason="archive_already_exists_today", archive=str(archive_file))
            return 0

        _emit_receipts_rotation(live_file=live_file, archive_file=archive_file,
                                keep_lines=len(plan["keep"]),
                                archive_lines=len(plan["overflow"]),
                                kept_starts=plan["kept_unfinished_v3_starts"],
                                dry_run=dry_run)
        os.replace(archive_tmp, archive_file)
        archive_tmp = None
    except ChainedLedgerRefused as exc:
        return _receipts_refused(exc, dry_run=False)
    except OSError as exc:
        _emit("ERROR", "receipts_io_error", error=str(exc))
        return 1
    finally:
        if archive_tmp is not None:
            try:
                os.unlink(archive_tmp)
            except OSError:
                pass

    _emit(
        "INFO",
        "receipts_done",
        archive=str(archive_file),
        archive_lines=len(plan["overflow"]),
        live_lines=len(plan["keep"]),
    )
    return 0


def _coid_load_digest(digest_file: Path) -> tuple[dict | None, int]:
    """Load and validate open_items_digest.json. Returns (digest, rc): rc=0 ok/skip, rc=1 error."""
    if not digest_file.exists():
        _emit("INFO", "open_items_digest_skip", reason="file_not_found", path=str(digest_file))
        return None, 0

    try:
        digest: dict = json.loads(digest_file.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        _emit("ERROR", "open_items_digest_parse_error", error=str(exc))
        return None, 1

    if not isinstance(digest, dict):
        _emit("ERROR", "open_items_digest_unexpected_schema", type=type(digest).__name__)
        return None, 1

    return digest, 0


def _coid_is_stale(entry: object, cutoff: datetime.datetime, fallback_ts: str | None = None) -> bool:
    """Return True if entry's best timestamp is older than cutoff."""
    if not isinstance(entry, dict):
        return False
    # Check common timestamp fields; closed_at and updated_at are used by recent_closures.
    raw = (
        entry.get("last_updated")
        or entry.get("closed_at")
        or entry.get("updated_at")
        or fallback_ts
    )
    if not raw:
        return False
    try:
        ts = datetime.datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=datetime.timezone.utc)
        return ts < cutoff
    except (ValueError, AttributeError):
        return False


def _coid_compact_entries(
    digest: dict,
    cutoff: datetime.datetime,
    digest_ts_fallback: str | None,
) -> tuple[dict, int]:
    """Evict stale list entries from digest dict. Returns (new_digest, total_evicted)."""
    new_digest: dict = {}
    total_evicted = 0

    for key, value in digest.items():
        if isinstance(value, list):
            fresh = [e for e in value if not _coid_is_stale(e, cutoff, fallback_ts=digest_ts_fallback)]
            evicted = len(value) - len(fresh)
            total_evicted += evicted
            new_digest[key] = fresh
        else:
            new_digest[key] = value

    return new_digest, total_evicted


def compact_open_items_digest(state_dir: Path, *, dry_run: bool = False) -> int:
    """Evict open_items_digest.json entries where last_updated >30d. Returns 0 on success."""
    digest_file = state_dir / "open_items_digest.json"

    digest, rc = _coid_load_digest(digest_file)
    if digest is None:
        return rc

    cutoff = datetime.datetime.now(tz=datetime.timezone.utc) - datetime.timedelta(days=OPEN_ITEMS_STALE_DAYS)
    # Digest-level timestamp used as fallback when a list entry carries no per-entry timestamp.
    # recent_closures entries only have {id, title, closed_reason, closed_at}; older digests
    # written before closed_at existed have no timestamp at all.  Using digest_generated ensures
    # those entries are still evicted once the whole digest is stale.
    digest_ts_fallback: str | None = digest.get("digest_generated") or digest.get("last_updated")

    new_digest, total_evicted = _coid_compact_entries(digest, cutoff, digest_ts_fallback)

    if total_evicted == 0:
        _emit("INFO", "open_items_digest_skip", reason="no_stale_entries")
        return 0

    _emit("INFO", "open_items_digest_evicting", evicted=total_evicted, dry_run=dry_run)
    if dry_run:
        return 0

    try:
        content = json.dumps(new_digest, indent=2, ensure_ascii=False) + "\n"
        _atomic_write_text(digest_file, content)
    except OSError as exc:
        _emit("ERROR", "open_items_digest_io_error", error=str(exc))
        return 1

    _emit("INFO", "open_items_digest_done", evicted=total_evicted)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="VNX state file compaction")
    parser.add_argument(
        "--mode",
        choices=["intelligence_archive", "receipts", "open_items_digest", "all"],
        default="all",
        help="Which compaction mode to run (default: all)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Describe what would be done without mutating any files",
    )
    parser.add_argument("--state-dir", type=Path, default=None,
                        help="State directory of the store to compact (default: that of this checkout's data dir)")
    args = parser.parse_args()

    state_dir = args.state_dir.expanduser().resolve() if args.state_dir else resolve_data_dir(__file__) / "state"
    if args.state_dir and not state_dir.is_dir():
        _emit("ERROR", "compact_state_no_such_store", state_dir=str(state_dir))
        return 1

    _emit("INFO", "compact_state_start", mode=args.mode, dry_run=args.dry_run, state_dir=str(state_dir))

    codes: list[int] = []

    if args.mode in ("intelligence_archive", "all"):
        codes.append(compact_intelligence_archive(state_dir, dry_run=args.dry_run))

    if args.mode in ("receipts", "all"):
        codes.append(compact_receipts(state_dir, dry_run=args.dry_run))

    if args.mode in ("open_items_digest", "all"):
        codes.append(compact_open_items_digest(state_dir, dry_run=args.dry_run))

    overall = max(codes) if codes else 0
    _emit("INFO", "compact_state_done", mode=args.mode, exit_code=overall)
    return overall


if __name__ == "__main__":
    sys.exit(main())
