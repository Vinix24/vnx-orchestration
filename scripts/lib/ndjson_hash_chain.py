"""NDJSON hash-chain for VNX audit ledger integrity (Task #17 PR-1).

Each NDJSON entry MAY include `prev_hash` metadata that references the SHA-256
of the prior entry's canonical-JSON body. This creates a tamper-evident chain.

Event-type conventions per session-handoff:
- backfill: historical entry retroactively added (no prev_hash for first backfilled)
- correction: supersedes prior entry (cites prior_entry_hash + reason)
- redaction: removes content from prior entry (preserves chain by tombstoning body)
- tombstone: marks entry deleted/withdrawn (preserves entry-id for chain continuity)

Per ADR-005: NDJSON-first principle preserved. Hash-chain is ADDITIVE metadata,
not a replacement.
"""
from __future__ import annotations

import fcntl
import gzip
import hashlib
import io
import json
import os
import re
import zlib
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, NamedTuple


GENESIS_HASH = "0" * 64  # Sentinel for first entry in chain

# ADR-029: a chain epoch begins with a dedicated marker entry whose prev_hash is
# GENESIS. The immutable pre-adoption entries form epoch 0 (legitimately
# unchained); every entry from a marker forward chains within its epoch. This
# lets chaining be adopted on an existing ledger without rewriting history
# (ADR-005 append-only preserved) and without flipping the fleet-wide integrity
# check RED on the first post-flip receipt.
EPOCH_MARKER_TYPE = "chain_epoch_start"
EPOCH_ANCHORED_TYPE = "chain_epoch_anchored"  # no marker: it says that git holds an anchor for ``epoch`` (ADR-034)


def canonical_json(obj: dict) -> str:
    """Canonical JSON serialization for stable hashing.

    Excludes 'prev_hash' field (it's the chain pointer itself).
    Stable key ordering, no whitespace.
    """
    filtered = {k: v for k, v in obj.items() if k != "prev_hash"}
    return json.dumps(filtered, sort_keys=True, separators=(",", ":"))


def compute_entry_hash(entry: dict) -> str:
    """SHA-256 of canonical-JSON body. Excludes prev_hash."""
    return hashlib.sha256(canonical_json(entry).encode("utf-8")).hexdigest()


def ledger_lock_path(ledger_path: Path) -> Path:
    """The ONE public lock primitive for a given ledger (ADR-034 §4).

    Byte-identical to ``append_receipt_internals.idempotency._lock_file_for``'s
    private path — the hot receipt-append path already locks here today via
    that private helper, so the live lock file for ``state/t0_receipts.ndjson``
    is unchanged and no migration is needed. This is now the single shared
    source of truth: ``append_receipt_payload`` (via ``idempotency``, itself
    unmodified by this ADR), ``append_chained_entry``, ``append_epoch_marker``,
    and ``chain_origin_anchor.seal_and_commit_origin`` all take this SAME lock
    around their critical sections — not independent locks on different paths
    (the original ADR-034 draft's bug, corrected before implementation).
    """
    return ledger_path.parent / "append_receipt.lock"


@contextmanager
def _ledger_locked(ledger_path: Path) -> Iterator[None]:
    """Hold ``ledger_lock_path(ledger_path)``'s flock for the wrapped block.

    Not re-entrant: ``fcntl.flock`` excludes by open-file-description, not by
    process, so a second ``open()`` + ``flock()`` of the same path from the
    same process would block on itself. A caller that already holds this lock
    (``seal_and_commit_origin``) must call the ``_locked`` suffixed internals
    below directly instead of re-entering this context manager (ADR-034 §4).
    """
    lock_path = ledger_lock_path(ledger_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as lock_handle:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)


def append_chained_entry(
    path: Path,
    entry: dict,
    *,
    event_type: str | None = None,
) -> str:
    """Append a new entry with prev_hash linking to last entry in file.

    Returns the hash of the newly-appended entry.

    If file is empty/missing: uses GENESIS_HASH as prev_hash.

    Event-type conventions:
    - None: regular entry (default)
    - 'backfill': historical entry — sets prev_hash to GENESIS_HASH
    - 'correction': must include 'corrects_hash' field
    - 'redaction': must include 'redacts_hash' field; body should be opaque
    - 'tombstone': must include 'tombstones_hash' field

    Holds ``ledger_lock_path(path)``'s flock around the read-tail + write
    critical section (ADR-034 §4) — previously unlocked, which let a
    concurrent writer race the tail-hash read.
    """
    with _ledger_locked(path):
        return _append_chained_entry_locked(path, entry, event_type=event_type)


def _append_chained_entry_locked(
    path: Path,
    entry: dict,
    *,
    event_type: str | None = None,
) -> str:
    """Body of ``append_chained_entry``, minus lock acquisition.

    Caller MUST already hold ``ledger_lock_path(path)``'s flock. Exists so
    ``seal_and_commit_origin`` (which holds the lock itself across a larger
    critical section) can append without a second, self-deadlocking
    ``flock()`` call on the same file from the same process.
    """
    if event_type == "backfill":
        prev_hash = GENESIS_HASH
    else:
        prev_hash = _read_last_hash(path) or GENESIS_HASH

    chained = {**entry, "prev_hash": prev_hash}
    if event_type:
        chained["event_type"] = event_type

    if event_type == "correction" and "corrects_hash" not in chained:
        raise ValueError("correction event requires 'corrects_hash' field")
    if event_type == "redaction" and "redacts_hash" not in chained:
        raise ValueError("redaction event requires 'redacts_hash' field")
    if event_type == "tombstone" and "tombstones_hash" not in chained:
        raise ValueError("tombstone event requires 'tombstones_hash' field")

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(chained) + "\n")

    return compute_entry_hash(chained)


def _iter_parsed(path: Path) -> Iterator[tuple[int, dict]]:
    """Yield (line_number, entry) for each parseable non-blank NDJSON line."""
    if not path.exists() or path.stat().st_size == 0:
        return
    with path.open("r", encoding="utf-8") as f:
        for line_no, line in enumerate(f, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                yield line_no, json.loads(line)
            except json.JSONDecodeError:
                continue


def epoch_state(path: Path) -> tuple[int, bool]:
    """Inspect a ledger's epoch state for the ADR-029 seal migration.

    Returns ``(max_epoch, chaining_active)``:
    - ``max_epoch``: highest ``epoch`` on any ``chain_epoch_start`` marker (0 if none).
    - ``chaining_active``: True when the LAST non-blank entry carries ``prev_hash``
      (a marker or a chained entry), so a newly-appended receipt would chain into
      the current epoch rather than land in an unchained prefix. When True the
      seal is a no-op — this is what makes ``chain_epoch_seal`` idempotent.
    """
    max_epoch = 0
    last_has_prev = False
    for _, entry in _iter_parsed(path):
        if entry.get("type") == EPOCH_MARKER_TYPE:
            try:
                max_epoch = max(max_epoch, int(entry.get("epoch", 0)))
            except (TypeError, ValueError):
                pass
            last_has_prev = True
        else:
            last_has_prev = "prev_hash" in entry
    return max_epoch, last_has_prev


def append_epoch_marker(path: Path, epoch: int) -> str:
    """Append a ``chain_epoch_start`` marker (``prev_hash == GENESIS``) opening ``epoch``.

    Append-only: never rewrites a historical line (ADR-005 preserved). Returns
    the marker entry's hash so the next appended receipt links to it.

    Holds ``ledger_lock_path(path)``'s flock around the append (ADR-034 §4) —
    previously unlocked.
    """
    with _ledger_locked(path):
        return _append_epoch_marker_locked(path, epoch)


def _append_epoch_marker_locked(path: Path, epoch: int, *, anchored: bool = False) -> str:
    """Body of ``append_epoch_marker``, minus lock acquisition.

    Caller MUST already hold ``ledger_lock_path(path)``'s flock. Exists so
    ``seal_and_commit_origin`` can open a new epoch inside its own
    already-held critical section without a second, self-deadlocking
    ``flock()`` call (ADR-034 §4); it passes ``anchored``, which keeps the nightly rotation away.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    marker, written = epoch_marker_bytes(path.read_bytes() if path.exists() else b"", epoch, anchored=anchored)
    with path.open("ab") as f:
        f.write(written)
        f.flush()
        os.fsync(f.fileno())
    return compute_entry_hash(marker)


def epoch_marker_bytes(ledger: bytes, epoch: int, *, anchored: bool = False) -> tuple[dict, bytes]:
    """The marker that opens ``epoch`` after ``ledger`` and names the one it closes (ADR-119), and the bytes to
    append. A torn tail is closed first, as ``idempotency._close_a_torn_tail`` does, in the closed epoch."""
    closer = _tail_closer(ledger)
    marker = {
        "type": EPOCH_MARKER_TYPE,
        "epoch": epoch,
        "epoch_ts": datetime.now(timezone.utc).isoformat(),
        "prev_hash": GENESIS_HASH,
        **split_epochs(ledger + closer)[-1].facts(),
        **({"anchored": True} if anchored else {}),
    }
    return marker, closer + json.dumps(marker).encode("utf-8") + b"\n"


def _tail_closer(ledger: bytes) -> bytes:
    if not ledger or ledger.endswith(b"\n"):
        return b""
    return b"\n" if _tail_entry(ledger.rsplit(b"\n", 1)[-1]) is not None else _TORN_TAIL_MARK + b"\n"


def anchored_epochs(ledger: bytes) -> list:
    """Every epoch that a line of the ledger calls anchored: a marker with the flag, or an entry of its own."""
    entries = [_tail_entry(raw) or {} for raw in ledger.split(b"\n") if b"chain_epoch_" in raw]
    return [entry.get("epoch") for entry in entries if entry.get("type") == EPOCH_ANCHORED_TYPE
            or (entry.get("type") == EPOCH_MARKER_TYPE and entry.get("anchored", False) is not False)]


def record_anchored_epoch_locked(path: Path, epoch: int) -> int:
    """Append the ``chain_epoch_anchored`` entry, unless the ledger has it; the epoch. Caller holds the lock."""
    ledger = path.read_bytes()
    if epoch not in anchored_epochs(ledger):
        closer = _tail_closer(ledger)
        entry = {"type": EPOCH_ANCHORED_TYPE, "epoch": epoch, "timestamp": datetime.now(timezone.utc).isoformat(),
                 "prev_hash": split_epochs(ledger + closer)[-1].facts()["prev_epoch_tail_hash"]}
        with path.open("ab") as f:
            f.write(closer + json.dumps(entry).encode("utf-8") + b"\n")
    return epoch


class LedgerEpoch(NamedTuple):
    """One epoch: its bytes from its marker up to the next one. Epoch 0 has no marker."""
    number: int | None  # None: the marker carries no usable number
    marker: dict | None
    raw: bytes

    def facts(self) -> dict:
        """What the marker after this epoch must say about it."""
        tail = next((e for e in map(_tail_entry, reversed(self.raw.split(b"\n"))) if e is not None), None)
        return {"prev_epoch": self.number, "prev_epoch_lines": self.raw.count(b"\n"),
                "prev_epoch_tail_hash": None if tail is None else compute_entry_hash(tail),
                "prev_epoch_sha256": hashlib.sha256(self.raw).hexdigest()}


def split_epochs(ledger: bytes) -> list[LedgerEpoch]:
    """The epochs in file order, never an empty list; an empty epoch 0 before a marker is left out."""
    cuts, at, words = [(0, None)], 0, EPOCH_MARKER_TYPE.encode("ascii")
    while (hit := ledger.find(words, at)) >= 0:
        start, end = ledger.rfind(b"\n", 0, hit) + 1, ledger.find(b"\n", hit)
        at = end + 1 if end >= 0 else len(ledger)
        entry = _tail_entry(ledger[start:at].rstrip(b"\n"))
        if entry is not None and entry.get("type") == EPOCH_MARKER_TYPE:
            cuts.append((start, entry))
    epochs = []
    for (start, marker), end in zip(cuts, [cut[0] for cut in cuts[1:]] + [len(ledger)]):
        number = 0 if marker is None else marker.get("epoch")
        usable = marker is None or (type(number) is int and number >= 1)
        epochs.append(LedgerEpoch(number if usable else None, marker, ledger[start:end]))
    return epochs[1:] if len(epochs) > 1 and not epochs[0].raw else epochs


MARKER_UNBOUND = "marker_without_prev_epoch"  # a marker from before ADR-119
_BINDING_REASONS = {"prev_epoch": "epoch_number_mismatch", "prev_epoch_lines": "epoch_lines_mismatch",
                    "prev_epoch_tail_hash": "epoch_tail_hash_mismatch", "prev_epoch_sha256": "epoch_sha256_mismatch"}


def epoch_binding_problems(closed: LedgerEpoch, marker: dict) -> list[str]:
    """Why ``marker`` does not vouch for the epoch before it; an empty list says that it does."""
    if not any(name in marker for name in _BINDING_REASONS):
        return [MARKER_UNBOUND]
    if closed.number is None or marker.get("epoch") != closed.number + 1:
        return ["epoch_number_mismatch"]
    return [_BINDING_REASONS[name] for name, value in closed.facts().items()
            if type(marker.get(name, ...)) is not type(value) or marker[name] != value]


SEGMENT_DATED, SEGMENT_EPOCH, SEGMENT_LIVE = "dated", "epoch", "live"


class LedgerSegment(NamedTuple):
    """One file of a ledger. ``read`` raises ``OSError`` for a missing or damaged archive, never empty bytes."""
    path: Path
    kind: str
    epoch: int | None = None
    snapshot: bytes | None = None  # the live file, as it was before the archives were listed

    def read(self) -> bytes:
        if self.snapshot is not None:
            return self.snapshot
        try:
            with gzip.open(self.path, "rb") as fh:
                return fh.read()
        except (EOFError, zlib.error) as exc:
            raise OSError(f"cannot decompress {self.path}: {exc}") from exc


def epoch_archive_path(path: Path, epoch: int) -> Path:
    return path.parent / "archive" / f"{path.stem}_epoch-{epoch:06d}.ndjson.gz"


def ledger_segments(path: Path) -> list[LedgerSegment]:
    """The dated archives, the epoch archives in order, then the live file, always (ADR-119 decision 11). It is
    read first, so a rotation in between hides nothing. An epoch in both places comes from the live file only, and
    an archive that must exist because a later epoch does is listed also when it is missing."""
    folder = path.parent / "archive"
    try:
        live = path.read_bytes()
    except FileNotFoundError:
        live = b""
    try:
        names = sorted(os.listdir(folder))
    except FileNotFoundError:
        names = []
    in_live = split_epochs(live)
    found = {name: re.fullmatch(re.escape(path.stem) + r"_epoch-(\d{6,})\.ndjson\.gz", name) for name in names
             if name.startswith(f"{path.stem}_") and name.endswith(".ndjson.gz")}
    numbers = {int(match[1]) for match in found.values() if match} - ({e.number for e in in_live} if live else set())
    numbers |= set(range(1, max([in_live[0].number or 0, *numbers])))
    oldest = in_live[0]
    if 1 in numbers and 0 not in numbers:  # only its marker says whether there was an epoch 0
        try:
            with gzip.open(epoch_archive_path(path, 1), "rb") as fh:
                oldest = split_epochs(fh.readline())[0]
        except (OSError, EOFError, zlib.error):  # vnx-silent-except: it is in the list, and its own read raises
            pass
    if oldest.number == 1 and (oldest.marker or {}).get("prev_epoch_lines", 0) != 0:
        numbers.add(0)
    return [*(LedgerSegment(folder / name, SEGMENT_DATED) for name, match in found.items() if not match),
            *(LedgerSegment(epoch_archive_path(path, n), SEGMENT_EPOCH, n) for n in sorted(numbers)),
            LedgerSegment(path, SEGMENT_LIVE, in_live[0].number, live)]


def _read_last_hash(path: Path) -> str | None:
    """Return hash of last entry in file, or None if file empty/missing."""
    if not path.exists() or path.stat().st_size == 0:
        return None

    last_line = None
    with path.open("rb") as f:
        try:
            f.seek(-2, 2)
            while f.read(1) != b"\n":
                f.seek(-2, 1)
        except OSError:
            # File smaller than 2 bytes — read whole thing
            f.seek(0)
        last_line = f.readline().decode("utf-8").strip()

    if not last_line:
        return None

    try:
        entry = json.loads(last_line)
        return compute_entry_hash(entry)
    except json.JSONDecodeError:
        return None


# Mirrors ``idempotency._TORN_TAIL_WINDOW``, pinned equal by tests/test_ndjson_hash_chain.py.
TAIL_WINDOW = 65536
TAIL_CHAINING, TAIL_UNCHAINED, TAIL_EMPTY, TAIL_AMBIGUOUS = "chaining", "unchained", "empty", "ambiguous"
_TORN_TAIL_MARK = b"\t#vnx-torn-tail-closed"  # ndjson_io.TORN_TAIL_CLOSED, kept import-free here


def read_ledger_tail(path: Path) -> tuple[str, str | None]:
    """``(state, entry_hash)`` of a ledger's last parseable entry, read from the end only.

    Public (ADR-083): the append path, ``ledger_health`` and H2's writer refusal share it.
    Lines are read back in ``TAIL_WINDOW`` chunks, each judged whole (one long record is not
    debris); at most ``TAIL_WINDOW`` bytes of blank or debris lines (unparseable, non-object,
    ``#vnx-torn-tail-closed``) are skipped, so it is never a full scan. ``chaining``: a marker
    or ``prev_hash``; ``unchained``: neither; ``empty``: read to the start, no entry;
    ``ambiguous``: the budget ran out first, and the caller refuses.
    """
    try:
        fh = path.open("rb")
    except FileNotFoundError:
        return TAIL_EMPTY, None
    with fh:
        pos, buf, end, skipped = fh.seek(0, os.SEEK_END), b"", 0, 0
        while pos > 0 or end > 0:  # buf[:end] is read but not yet judged
            nl = buf.rfind(b"\n", 0, end)
            while nl < 0 and pos > 0:
                start = max(0, pos - TAIL_WINDOW)
                chunk = os.pread(fh.fileno(), pos - start, start)
                buf, end, pos = chunk + buf[:end], end + len(chunk), start
                nl = buf.rfind(b"\n", 0, end)
            raw, end = buf[nl + 1:end], max(nl, 0)
            entry = _tail_entry(raw)
            if entry is not None:
                chains = entry.get("type") == EPOCH_MARKER_TYPE or "prev_hash" in entry
                return (TAIL_CHAINING if chains else TAIL_UNCHAINED), compute_entry_hash(entry)
            skipped += len(raw) + 1
            if skipped > TAIL_WINDOW and (pos > 0 or end > 0):  # stopped short of the start
                return TAIL_AMBIGUOUS, None
    return TAIL_EMPTY, None


def _tail_entry(raw: bytes) -> dict | None:
    """The JSON object on one tail line, or None for a blank or debris line."""
    if not raw.strip() or raw.endswith(_TORN_TAIL_MARK):
        return None
    try:
        entry = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return entry if isinstance(entry, dict) else None


MARKER_SCAN_BLOCK = 1 << 20  # bytes per read of carries_epoch_marker


def carries_epoch_marker(path: Path) -> bool:
    """Whether any line of the ledger is an epoch marker: ``epoch_state(path)[0] >= 1`` without parsing it all.

    Each raw block runs on to the end of its line, so no marker falls across two. Only a line with
    the marker's words is parsed: they may also stand in the text of a receipt.
    """
    words = EPOCH_MARKER_TYPE.encode("ascii")
    with path.open("rb") as fh:
        while block := fh.read(MARKER_SCAN_BLOCK):
            block += fh.readline()
            for raw in block.split(b"\n") if words in block else ():
                entry = _tail_entry(raw) if words in raw else None
                if entry is not None and entry.get("type") == EPOCH_MARKER_TYPE:
                    return True
    return False


TAIL_SEALED = "sealed"  # tail without prev_hash on a ledger that carries an epoch marker


class ChainedLedgerRefused(RuntimeError):
    """A writer that does not chain met a ledger it would break (ADR-083, H2)."""

    def __init__(self, ledger_path: Path, state: str) -> None:
        self.ledger_path, self.state = ledger_path, state
        super().__init__(f"refusing to write {ledger_path}: tail is {state}; a writer that does not "
                         "chain never touches a chained, sealed or ambiguous ledger (ADR-083)")


def refuse_chained_locked(ledger_path: Path) -> str:
    """Raise ``ChainedLedgerRefused`` unless the ledger is ``empty`` or ``unchained`` and never sealed.

    Caller MUST already hold ``ledger_lock_path(ledger_path)``'s flock, e.g. from inside the
    callback of ``state_writer.rewrite_locked`` (its sentinel for ``t0_receipts.ndjson`` is that
    same lock file), so the check and the mutation are one critical section. Returns the state.
    """
    state, _ = read_ledger_tail(ledger_path)
    if state == TAIL_UNCHAINED and epoch_state(ledger_path)[0] >= 1:
        state = TAIL_SEALED
    if state not in (TAIL_EMPTY, TAIL_UNCHAINED):
        raise ChainedLedgerRefused(ledger_path, state)
    return state


@contextmanager
def unchained_write(ledger_path: Path) -> Iterator[str]:
    """Hold the ledger lock, refuse a chained ledger, and yield the tail state with the lock held.

    The guard for a writer that does not stamp ``prev_hash``: its whole mutation runs inside
    this block. A missing ledger is ``empty`` and the writer works as before.
    """
    with _ledger_locked(ledger_path):
        yield refuse_chained_locked(ledger_path)


def chain_receipts_variable_on(*, state_dir: Path | None = None) -> bool:
    """Resolve the switch for the ledger's project; warn and fall back on config read errors.

    With no explicit store, retain the process's normal config resolution. An explicit
    store never borrows the ambient project row. Config failures must not lose receipts.
    Fallback uses global and default layers only: project rows are excluded, with
    existing override and env precedence preserved (override > global config > env > default).
    """
    import config_registry
    import config_runtime
    from vnx_paths import project_id_from_state_dir

    key = "VNX_HASH_CHAIN_REQUIRED"
    if state_dir is None:
        return config_runtime.get_bool(key)

    project_id = project_id_from_state_dir(state_dir)
    strict = None
    if project_id:
        if config_runtime.autowire(state_dir=state_dir, project_id=project_id):
            strict = config_runtime.strict_resolver()
    else:
        config_runtime.logger.warning(
            "config_runtime: %s: could not derive project_id for state_dir=%s; "
            "ignoring project rows (global and default layers only); "
            "existing override and env precedence preserved: override > global config > env > default",
            key, state_dir,
        )

    resolver = None
    if strict is not None:
        store_resolver, project_id = strict

        def resolver(pid, requested_key):
            try:
                return store_resolver(pid, requested_key)
            except Exception as exc:
                # resolve_with_source logs this context and returns project_config_error.
                raise RuntimeError(f"state_dir={state_dir}: {type(exc).__name__}: {exc}") from exc

    value, source = config_registry.resolve_with_source(
        key, project_id, resolver, use_default_resolver=False, strict_resolver=True,
    )
    if source in config_registry.ERROR_SOURCES:
        # The strict read has logged the failure; continue without the unreadable layer.
        value, _ = config_registry.resolve_with_source(key, use_default_resolver=False)
    return value is not None and value.strip().lower() in ("1", "true", "yes", "on")


def append_chains(tail_state: str, *, state_dir: Path | None = None) -> bool:
    """ADR-083 precedence: a ``chaining`` tail chains; otherwise the variable decides."""
    return tail_state == TAIL_CHAINING or chain_receipts_variable_on(state_dir=state_dir)


def verify_chain(path: Path, data: bytes | None = None) -> tuple[bool, list[dict], str]:
    """Verify the hash-chain integrity of an NDJSON ledger (ADR-029 epoch-aware).

    Returns (is_valid, violations_list, status) where status is one of:

    - "unchained": no entry carries prev_hash and there is no chain_epoch_start
      marker — chaining was never enabled (VNX_HASH_CHAIN_REQUIRED default off).
      Integrity cannot be verified; NOT an error. is_valid=True.
    - "verified": the ledger chains from a single GENESIS with no unchained
      prefix and no explicit epoch marker. is_valid=True.
    - "verified-segmented": a legitimate ADR-029 layout — an immutable unchained
      epoch-0 prefix and/or one or more explicit chain_epoch_start epochs, each
      chained intact. is_valid=True.
    - "broken": a within-epoch prev_hash mismatch, an unchained entry INSIDE a
      chained epoch, a chained entry with no preceding epoch marker after an
      unchained prefix (a naive VNX_HASH_CHAIN_REQUIRED flip that skipped the seal),
      an epoch marker whose prev_hash != GENESIS, or unparseable lines.
      is_valid=False.

    Threat-model note (ADR-029, accepted residual): epoch-0 history and the
    relocation of an epoch boundary are NOT defended here. A local actor with
    write access to the ledger can strip a prefix, insert a fresh
    chain_epoch_start marker, and re-chain the remainder — this verifies. A
    ledger is only as trustworthy as its first sealed epoch onward; full
    tamper-evidence against a local attacker needs an EXTERNAL append-only
    anchor (out of scope for ADR-029 — a future epoch-seal-anchor ADR). This
    check detects accidental corruption and within-epoch tampering, the
    governance value ADR-023/ADR-029 target. Flag stays default-off until the
    fleet-wide seal migration lands.

    violations_list contains dicts with: line_number and one of
    expected_prev_hash/actual_prev_hash, 'error', or 'note'.
    ``data``, from ``verify_ledger``, is walked instead of the file: the bytes of an archive.
    """
    entries: list[tuple[int, dict]] = []
    parse_errors: list[dict] = []

    if data is None and (not path.exists() or path.stat().st_size == 0):
        return (True, [], "unchained")

    with path.open("r", encoding="utf-8") if data is None else io.TextIOWrapper(io.BytesIO(data), "utf-8") as f:
        for line_no, line in enumerate(f, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                entries.append((line_no, json.loads(line)))
            except json.JSONDecodeError as e:
                parse_errors.append({"line_number": line_no, "error": f"invalid JSON: {e}"})

    if parse_errors and not entries:
        return (False, parse_errors, "broken")
    if not entries:
        return (True, [], "unchained")

    violations: list[dict] = list(parse_errors)
    in_chain = False    # currently inside a chained epoch
    saw_chain = False   # any chained content at all (marker or chained entry)
    saw_prefix = False  # an unchained epoch-0 prefix entry
    saw_marker = False  # an explicit chain_epoch_start marker
    expected_prev = GENESIS_HASH

    for line_no, entry in entries:
        is_marker = entry.get("type") == EPOCH_MARKER_TYPE
        has_prev = "prev_hash" in entry
        actual_prev = entry.get("prev_hash")

        if is_marker:
            saw_chain = True
            saw_marker = True
            if actual_prev != GENESIS_HASH:
                violations.append({
                    "line_number": line_no,
                    "expected_prev_hash": GENESIS_HASH,
                    "actual_prev_hash": actual_prev,
                    "note": "chain_epoch_start marker must anchor to GENESIS",
                })
            in_chain = True
            expected_prev = compute_entry_hash(entry)
            continue

        if not in_chain:
            # Leading region: the epoch-0 unchained prefix, or the first chained
            # entry of a marker-less GENESIS chain.
            if has_prev:
                saw_chain = True
                if actual_prev == GENESIS_HASH and not saw_prefix:
                    # Chained from the first line — a marker-less "verified" chain.
                    in_chain = True
                    expected_prev = compute_entry_hash(entry)
                else:
                    # Chained entry after an unchained prefix, or anchored to a
                    # non-GENESIS hash, with no chain_epoch_start marker: the
                    # naive-flip / unsealed case.
                    violations.append({
                        "line_number": line_no,
                        "note": "chained entry without a preceding chain_epoch_start marker (unsealed / naive flip)",
                    })
                    in_chain = True
                    expected_prev = compute_entry_hash(entry)
            else:
                saw_prefix = True
        else:
            # Inside a chained epoch.
            if not has_prev:
                violations.append({
                    "line_number": line_no,
                    "note": "unchained entry inside a chained epoch",
                })
            elif actual_prev != expected_prev:
                violations.append({
                    "line_number": line_no,
                    "expected_prev_hash": expected_prev,
                    "actual_prev_hash": actual_prev,
                })
            expected_prev = compute_entry_hash(entry)

    if violations:
        return (False, violations, "broken")
    if not saw_chain:
        return (True, [], "unchained")
    if saw_prefix or saw_marker:
        return (True, [], "verified-segmented")
    return (True, [], "verified")


def verify_ledger(path: Path) -> tuple[bool, list[dict], str]:
    """``verify_chain`` for a ledger and its archives, with the same answers (ADR-119 decision 11). Every marker is
    checked against the epoch before it; one from before ADR-119 passes only inside a file. A violation names its
    ``segment`` and, outside the walk itself, a ``reason``. A dated archive is read and never verified."""
    segments = ledger_segments(path)
    archived = any(segment.kind == SEGMENT_EPOCH for segment in segments)
    violations: list[dict] = []
    before: LedgerEpoch | None = None  # the last epoch of the segment before; None: none, or unreadable
    for segment in segments:
        try:
            data = segment.read()
            if segment.kind == SEGMENT_DATED:
                continue
            _ok, found, status = verify_chain(segment.path, data)
        except (OSError, UnicodeDecodeError) as exc:
            if segment.kind == SEGMENT_LIVE:
                raise
            reason = "archive_missing" if isinstance(exc, FileNotFoundError) else "archive_unreadable"
            violations.append({"segment": segment.path.name, "reason": reason, "error": str(exc)})
            before = None
            continue
        epochs = split_epochs(data)
        reasons = []
        if segment.kind == SEGMENT_EPOCH and (len(epochs) != 1 or epochs[0].number != segment.epoch):
            reasons.append("epoch_number_mismatch")  # the name and the content disagree
        if segment.kind == SEGMENT_LIVE and archived and epochs[0].marker is None:
            reasons.append("live_without_marker" if data else "live_missing")
        if before is not None and epochs[0].marker is not None:
            reasons += epoch_binding_problems(before, epochs[0].marker)
        for closed, epoch in zip(epochs, epochs[1:]):
            reasons += [r for r in epoch_binding_problems(closed, epoch.marker or {}) if r != MARKER_UNBOUND]
        violations += [{"segment": segment.path.name, **item} for item in [*found, *({"reason": r} for r in reasons)]]
        before = epochs[-1]
    if violations:
        return False, violations, "broken"
    return True, [], "verified-segmented" if archived else status


def walk_chain(path: Path) -> Iterator[tuple[int, dict, str]]:
    """Yield (line_number, entry, computed_hash) for each chain entry."""
    with path.open("r", encoding="utf-8") as f:
        for line_no, line in enumerate(f, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
                yield (line_no, entry, compute_entry_hash(entry))
            except json.JSONDecodeError:
                continue
