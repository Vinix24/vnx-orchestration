"""start_line_lookup.py: the start line of one dispatch, read from the ledger (ADR-119 decisions 2 and 11)."""
from __future__ import annotations

import io
import json
import logging
import re
from pathlib import Path
from typing import Any, BinaryIO, Dict, Iterator, Optional, Tuple, Union

from identity_block import LOOKUP_FAILED
from ndjson_hash_chain import ledger_segments
from ndjson_io import TORN_TAIL_CLOSED
from receipt_schema import DISPATCH_STARTED_EVENT_TYPE

logger = logging.getLogger(__name__)
_BLOCK_BYTES = 8 * 1024 * 1024


def latest_start_line(project_id: str, dispatch_id: str, state_dir: Any) -> Union[Dict[str, Any], str, None]:
    """The ``dispatch_started`` line with the highest ``attempt`` of exactly ``(project_id, dispatch_id)``.

    The archives are opened, newest first, only when the live file has none. ``None``: every segment was read;
    ``identity_block.LOOKUP_FAILED``: one cannot be, or a line that names this id is broken. An unterminated
    last line of the live file is no failure. Never raises.
    """
    if not (isinstance(dispatch_id, str) and dispatch_id.strip()):
        return None
    try:
        ledger, found = Path(state_dir) / "t0_receipts.ndjson", None
        if ledger.exists():
            with ledger.open("rb") as handle:
                found = _highest_attempt(handle, project_id, dispatch_id)
        archives = () if found else reversed(ledger_segments(ledger)[:-1])  # the last one is the live file
        for segment in archives:
            whole = io.BytesIO(segment.read() + b"\n")  # an archive has no torn tail
            if found := _highest_attempt(whole, project_id, dispatch_id):
                break
        return found
    except Exception as exc:  # vnx-broad-except: the caller books an audit line; the failure is its answer
        logger.warning("start_line_lookup: no answer for %s in %s: %r", dispatch_id, state_dir, exc)
        return LOOKUP_FAILED


def _highest_attempt(handle: BinaryIO, project_id: str, dispatch_id: str) -> Optional[Dict[str, Any]]:
    needle = dispatch_id.encode("utf-8")
    whole_id = re.compile(rb"(?<![A-Za-z0-9._-])" + re.escape(needle) + rb"(?![A-Za-z0-9._-])")
    best: Tuple[int, Optional[Dict[str, Any]]] = (0, None)
    for raw, terminated in _lines_with(handle, needle):
        try:
            line = json.loads(raw)
        except ValueError:
            if terminated and not raw.endswith(TORN_TAIL_CLOSED) and whole_id.search(raw):
                raise
            continue
        if (isinstance(line, dict) and line.get("event_type") == DISPATCH_STARTED_EVENT_TYPE
                and line.get("dispatch_id") == dispatch_id and line.get("project_id") == project_id):
            attempt = line.get("attempt")
            rank = attempt if isinstance(attempt, int) and not isinstance(attempt, bool) else 0
            if rank >= best[0]:
                best = (rank, line)
    return best[1]


def _lines_with(handle: BinaryIO, needle: bytes) -> Iterator[Tuple[bytes, bool]]:
    """Every line that holds *needle* (a raw byte search, far cheaper than parsing), and whether it ends."""
    while block := handle.read(_BLOCK_BYTES):
        block += handle.readline()  # finish the line the block was cut in
        at = block.find(needle)
        while at >= 0:
            end = block.find(b"\n", at)
            yield block[block.rfind(b"\n", 0, at) + 1:end if end >= 0 else len(block)], end >= 0
            at = block.find(needle, end) if end >= 0 else -1
