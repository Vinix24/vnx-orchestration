"""ndjson_io.py — durable NDJSON append fsync + torn-tail-safe read.

Two primitives shared by the governance audit trail (``t0_receipts.ndjson`` and
its sibling gate/event NDJSON streams):

  iter_text_lines(path) The lines of a file as text, one at a time.
  tail_text_lines(path, count)
                        The last ``count`` lines, read from the end in blocks.

  fsync_fileno(fh)      Best-effort ``os.fsync`` of an open append handle so the
                        record is on disk before the ``fcntl.flock`` releases.
                        Degrades gracefully (logged warning, returns False) on a
                        filesystem that rejects fsync — never raises, so it can
                        sit inside an existing write error-contract untouched.

  iter_ndjson(path)     Iterate parsed records, skipping a torn/partial final
  read_ndjson(path)     line left by a crash mid-append instead of raising. A
                        partial last record must never break the reader.

  read_ndjson_strict    Same parsing, but only the torn tail (the final fragment
                        of a file that does not end in a newline) may be
                        unparseable; an optional predicate scopes the refusal.

  read_ndjson_strict_bytes
                        The same rule over an in-memory blob (a ledger window read
                        from an offset), for readers that never hold the whole file.

  scan_ndjson_lines     The one torn-tail rule, per line; its readers (door,
  scan_ndjson_stream    finalizer, append tail, sweep, report) never re-derive it.
                        The stream form yields the same tuples from a binary
                        handle one line at a time, holding no more than that line
                        (the sweep's ledger read: OI-2559).

Posix-only paths (the audit trail is written with ``fcntl.flock`` on posix);
``os.fsync`` is available on every platform this repo targets.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, BinaryIO, Callable, Iterator, List, Optional, Tuple, Union

logger = logging.getLogger(__name__)

PathLike = Union[str, "os.PathLike[str]", Path]

# The append closer's seal on a crash fragment: the only line ending in this is debris.
TORN_TAIL_CLOSED = b"\t#vnx-torn-tail-closed"

TAIL_BLOCK_BYTES = 64 * 1024


def iter_text_lines(path: PathLike) -> Iterator[str]:
    """The lines of ``path`` without their newline, one at a time.

    Split on the newline byte only and decoded with ``errors="ignore"``; a last line
    without a newline is a line, an empty file has none. ``OSError`` goes to the caller.
    """
    with open(path, "rb") as fh:
        for raw in fh:
            yield raw.removesuffix(b"\n").decode("utf-8", errors="ignore")


def tail_text_lines(path: PathLike, count: int, *,
                    block_size: int = TAIL_BLOCK_BYTES) -> List[str]:
    """The last ``count`` lines of ``path``, split and decoded as ``iter_text_lines`` does.

    Read from the end in blocks, never more than those lines and one block.
    ``OSError`` goes to the caller.
    """
    if count <= 0:
        return []
    blocks: List[bytes] = []
    with open(path, "rb") as fh:
        position = fh.seek(0, os.SEEK_END)
        wanted, seen = count, 0
        while position > 0 and seen < wanted:
            step = min(block_size, position)
            position -= step
            fh.seek(position)
            block = fh.read(step)
            if not blocks and block.endswith(b"\n"):
                wanted += 1  # the file's final newline ends the last line, it starts none
            blocks.append(block)
            seen += block.count(b"\n")
    lines = b"".join(reversed(blocks)).split(b"\n")
    if not lines[-1]:
        lines.pop()
    return [line.decode("utf-8", errors="ignore") for line in lines[-count:]]


def fsync_fileno(fh: Any, *, context: str = "") -> bool:
    """Best-effort ``os.fsync`` of an open file handle.

    Durability step for a locked NDJSON append: flushes the OS page cache to
    stable storage so an appended record survives a crash before the append
    lock is released. On a filesystem that does not support fsync (rare — some
    network/overlay mounts raise ``OSError``) the failure is logged and
    swallowed so it never escalates past the caller's existing error contract.

    Returns True when the sync succeeded, False when it degraded.
    """
    try:
        os.fsync(fh.fileno())
        return True
    except (OSError, ValueError) as exc:
        logger.warning(
            "ndjson_io: fsync failed%s (durability degraded, record kept): %s",
            f" for {context}" if context else "",
            exc,
        )
        return False


def iter_ndjson(path: PathLike) -> Iterator[Any]:
    """Yield parsed JSON records from an NDJSON file, tolerating a torn tail.

    A crash mid-append can leave the file's final record partial (truncated
    JSON, or missing its trailing newline). That torn tail is skipped instead
    of raising, so a reader is never broken by an incomplete last line. Blank
    lines are skipped. A malformed line that is NOT the final record is genuine
    mid-file corruption: it is skipped with a WARNING (the reader stays alive
    and the anomaly is surfaced) rather than silently accepted. A missing file
    yields nothing.
    """
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        return
    if not text:
        return

    lines = text.splitlines()

    # Only the final element after the last newline may be unparseable (K-9c rule 2).
    last_content_idx = -1
    if not text.endswith("\n") and text.rsplit("\n", 1)[-1].strip():
        last_content_idx = len(lines) - 1

    for idx, raw in enumerate(lines):
        line = raw.strip()
        if not line:
            continue
        try:
            yield json.loads(line)
        except json.JSONDecodeError:
            if line.endswith(TORN_TAIL_CLOSED.decode()):
                logger.warning("ndjson_io: closed torn fragment on line %d in %s", idx + 1, p)
            elif idx == last_content_idx:
                # Torn tail — expected after a crash mid-append. Skip quietly.
                logger.debug("ndjson_io: skipping torn tail line in %s", p)
            else:
                logger.warning(
                    "ndjson_io: skipping malformed NDJSON line %d in %s", idx + 1, p
                )


def read_ndjson(path: PathLike) -> List[Any]:
    """Eager list form of :func:`iter_ndjson` (torn-tail-safe)."""
    return list(iter_ndjson(path))


class NdjsonCorruptionError(ValueError):
    """An unparseable line that is NOT the torn tail: the file cannot be read as evidence."""

    def __init__(self, path: PathLike, line_number: int, detail: str):
        self.path, self.line_number, self.detail = path, line_number, detail
        super().__init__(f"unparseable line {line_number} of {path} "
                         f"(interior corruption, not a torn tail): {detail}")


def _line_verdict(number: int, raw: bytes, *, torn: bool
                  ) -> Optional[Tuple[int, bytes, Any, Optional[Exception], bool]]:
    """The ONE per-line decision both readers share: blank skipped, else parsed or (error, torn).

    ``torn`` is only ever set by the caller for the final fragment of a file that
    does not end in a newline (K-9c rule 2); it is carried onto a parse failure and
    nowhere else, so a broken newline-terminated line stays interior corruption.
    """
    if not raw.strip():
        return None
    try:
        return number, raw, json.loads(raw.decode("utf-8").strip()), None, False
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return number, raw, None, exc, torn


def scan_ndjson_lines(data: bytes) -> Iterator[Tuple[int, bytes, Any, Optional[Exception], bool]]:
    """(number, raw, record, error, torn) per line — the ONE torn-tail rule.

    ``torn`` is only the final fragment of a blob that does not end in a newline:
    such a fragment was never written completely by a crash mid-append. A broken
    final line that DOES end in a newline was committed whole, so it is interior
    corruption, exactly like any broken line before it. Decided on the blob's last
    split element, never on the last non-blank line (K-9c rule 2).
    """
    parts = data.split(b"\n")
    torn_idx = len(parts) - 1 if not data.endswith(b"\n") else -1
    for index, raw in enumerate(parts):
        verdict = _line_verdict(index + 1, raw, torn=index == torn_idx)
        if verdict is not None:
            yield verdict


def scan_ndjson_stream(handle: BinaryIO
                       ) -> Iterator[Tuple[int, bytes, Any, Optional[Exception], bool]]:
    """The same tuples as ``scan_ndjson_lines(handle.read())``, one line at a time.

    ``handle`` is a binary file handle read in line order. Only the chunk just read
    is ever held: the reader never keeps the blob or the records, so a ledger of any
    size costs one line's memory. Chunks are numbered as the blob reader numbers
    them. The final chunk of a file that does not end in a newline is the torn
    fragment; any earlier break is interior corruption (K-9c rule 2).
    """
    for number, raw_line in enumerate(handle, start=1):
        terminated = raw_line.endswith(b"\n")
        verdict = _line_verdict(number, raw_line[:-1] if terminated else raw_line,
                                torn=not terminated)
        if verdict is not None:
            yield verdict


def read_ndjson_strict_bytes(
    data: bytes,
    *,
    source: PathLike = "<bytes>",
    predicate: Optional[Callable[[str], bool]] = None,
) -> List[Any]:
    """Parsed records from an in-memory blob; the torn-tail decision is ``scan_ndjson_lines``.

    ``predicate`` scopes the refusal: an interior break raises only when it holds for
    that line's raw text (decoded with ``errors="replace"``, never U+FFFD silently lost),
    and is otherwise skipped with a WARNING. A broken line ending in ``TORN_TAIL_CLOSED`` is
    debris: skipped with a WARNING whatever the predicate says.
    """
    records: List[Any] = []
    for number, raw, record, error, torn in scan_ndjson_lines(data):
        if error is None:
            records.append(record)
        elif raw.endswith(TORN_TAIL_CLOSED):
            logger.warning("ndjson_io: closed torn fragment on line %d of %s", number, source)
        elif torn:
            logger.debug("ndjson_io: skipping torn tail line %d in %s", number, source)
        elif predicate is None or predicate(raw.decode("utf-8", errors="replace")):
            raise NdjsonCorruptionError(source, number, str(error))
        else:
            logger.warning("ndjson_io: skipping malformed NDJSON line %d in %s", number, source)
    return records


def read_ndjson_strict_naming(data: bytes, text: str, *, source: PathLike = "<bytes>") -> List[Any]:
    """``read_ndjson_strict_bytes`` for the lines whose raw text holds ``text``; no other line is parsed."""
    needle, records, at = text.encode("utf-8"), [], 0
    while needle and (hit := data.find(needle, at)) >= 0:
        start, end = data.rfind(b"\n", 0, hit) + 1, data.find(b"\n", hit)
        at = end + 1 if end >= 0 else len(data)
        try:
            records += read_ndjson_strict_bytes(data[start:at], source=source)
        except NdjsonCorruptionError as exc:
            raise NdjsonCorruptionError(source, data.count(b"\n", 0, start) + 1, exc.detail) from exc
    return records


def read_ndjson_strict(
    path: PathLike, predicate: Optional[Callable[[str], bool]] = None
) -> List[Any]:
    """Parsed records; only an unterminated final fragment (torn) may be unparseable.

    A broken final line that ends in a newline was written completely, so it is
    interior corruption; so is one that is not UTF-8. ``TORN_TAIL_CLOSED`` debris is skipped.
    ``predicate`` scopes the refusal: an interior break raises only when it holds for
    that line's raw text, and is otherwise skipped with a WARNING.
    """
    try:
        data = Path(path).read_bytes()
    except FileNotFoundError:
        return []
    return read_ndjson_strict_bytes(data, source=path, predicate=predicate)


__all__ = ["NdjsonCorruptionError", "TORN_TAIL_CLOSED", "fsync_fileno", "iter_ndjson",
           "read_ndjson_strict_naming", "iter_text_lines", "tail_text_lines",
           "read_ndjson", "read_ndjson_strict", "read_ndjson_strict_bytes", "scan_ndjson_lines",
           "scan_ndjson_stream"]
