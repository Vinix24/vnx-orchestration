"""``reproductions.ndjson`` in the state directory: what was asked and what each run gave (ADR-126, decision 7).

Lines are only added, under the locks of ``append_locked``; a ledger that cannot be read whole refuses every read and write.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from atomic_io import atomic_write_text
from lane_publication import _ID_RE
from state_writer import append_locked
from vnx_paths import refuse_real_central_store_write_under_test_runner

LEDGER, STORE = "reproductions.ndjson", "reproductions"
ASKED = ("project_id", "dispatch_id", "finding_id", "finding_sha256", "old", "provider", "model")  # and ``builds``
RESULT = ("new", "test_sha256", "runs", "independence", "verdict", "old_side", "reason", "evidence")


class Refused(ValueError):
    """``args`` is (reason code, detail); nothing was written."""


class LedgerUnreadable(Refused):
    """The reason code is ``ledger_unreadable``."""


def valid_id(dispatch_id) -> bool:
    return isinstance(dispatch_id, str) and bool(_ID_RE.fullmatch(dispatch_id)) and ".." not in dispatch_id


def _parse(data: bytes) -> list:
    """Splits on the byte ``\\n`` only: ``splitlines`` also cuts at a U+2028 inside a string (#3751)."""
    *lines, rest = data.split(b"\n")
    if rest:
        raise LedgerUnreadable("ledger_unreadable", "the last line has no newline")
    try:
        parsed = [json.loads(raw.decode("utf-8")) for raw in lines]
    except ValueError as exc:
        raise LedgerUnreadable("ledger_unreadable", str(exc)) from exc
    if not all(isinstance(line, dict) for line in parsed):
        raise LedgerUnreadable("ledger_unreadable", "a line is no JSON object")
    return parsed


def read_lines(state_dir) -> list:
    """Every line, parsed; no file is an empty list, anything unreadable is ``LedgerUnreadable``."""
    try:
        return _parse((Path(state_dir) / LEDGER).read_bytes())
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise LedgerUnreadable("ledger_unreadable", str(exc)) from exc


def _of(lines: list, kind: str, project_id: str, dispatch_id: str) -> list:
    wanted = {"kind": kind, "project_id": project_id, "dispatch_id": dispatch_id}
    return [line for line in lines if all(line.get(name) == value for name, value in wanted.items())]


def _check_fields(line: dict) -> None:
    wrong = {*ASKED, "builds"} ^ set(line)
    builds = line.get("builds") if isinstance(line.get("builds"), list) else []
    values = [*(line.get(name) for name in ASKED), *(builds or [None])]
    if wrong or not all(isinstance(value, str) and value.strip() for value in values) or not valid_id(line["dispatch_id"]):
        raise Refused("field_refused", f"missing, empty or unknown field; not in both lists: {sorted(wrong)}")


def _append(state_dir, line: dict, check: Callable[[list], None]) -> dict:
    """Append *line* unless *check*, which gets the parsed lines under the lock, raises."""
    line = {**line, "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")}
    json.dumps(line, allow_nan=False)  # ValueError: a NaN is no JSON
    append_locked(Path(state_dir) / LEDGER, line, skip_if=lambda data: bool(check(_parse(data))))
    return line


def record_asked(state_dir, line: dict, refuse: Optional[Callable[[list], Optional[str]]] = None) -> dict:
    """Write one request and return its line; ``kind`` and ``ts`` are set here. A field that is wrong, a second request
    of the dispatch and a reason of *refuse* (it gets the parsed lines under the lock) raise ``Refused``."""
    _check_fields(line)

    def check(lines: list) -> None:
        asked = _of(lines, "asked", line["project_id"], line["dispatch_id"])
        reason = "already_asked" if asked else refuse(lines) if refuse else None
        if reason is not None:
            raise Refused(reason, line["dispatch_id"])
    return _append(state_dir, {"kind": "asked", **line}, check)


def asked_for(state_dir, project_id: str, dispatch_id: str) -> Optional[dict]:
    """The one request of this dispatch, or ``None``; two make the ledger unreadable."""
    found = _of(read_lines(state_dir), "asked", project_id, dispatch_id)
    if len(found) > 1:
        raise LedgerUnreadable("ledger_unreadable", f"{len(found)} requests of {dispatch_id}")
    return found[0] if found else None


def check_same_file(lines: list, asked: dict, test_sha256: str) -> None:
    """Refuse when an earlier result of the dispatch names another test file."""
    if any(line.get("test_sha256") != test_sha256 for line in _of(lines, "result", asked["project_id"], asked["dispatch_id"])):
        raise Refused("test_file_changed", "an earlier result names another test file")


def record_result(state_dir, asked: dict, result: dict) -> dict:
    """Write one run of the program, with the keys of *asked*, and return its line."""
    if set(result) != set(RESULT):
        raise Refused("field_refused", f"missing or unknown: {sorted(set(result) ^ set(RESULT))}")
    return _append(state_dir, {**asked, "kind": "result", **result},
                   lambda lines: check_same_file(lines, asked, result["test_sha256"]))


def store_evidence(state_dir, dispatch_id: str, name: str, files: dict) -> str:
    """Write ``{file name: bytes}`` in a new folder of the dispatch and return its path below *state_dir*. The files and
    then every folder on the way are on disk when this returns; ``OSError`` when one is not, or the folder exists."""
    folder = Path(state_dir) / STORE / dispatch_id / name
    refuse_real_central_store_write_under_test_runner(folder)
    folder.mkdir()
    for file_name, data in files.items():
        atomic_write_text(folder / file_name, data.decode("latin-1"), encoding="latin-1")  # every byte to itself
    for path in (folder, *folder.parents[:3]):
        handle = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(handle)
        finally:
            os.close(handle)
    return str(folder.relative_to(state_dir))
