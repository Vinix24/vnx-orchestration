"""V-5: which dispatch attempts are owed a contract check, read forward from the ledger itself.

A ``report_ingested`` is no outcome (ADR-045 decision 2): its check waits for the end line of the attempt. One state file
holds the byte position and what was found before it. An unreadable file is exit 1 and leaves the state as it was."""
import json
import subprocess
import sys
import time
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import Any, Dict, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from atomic_io import atomic_write_text, slot_lock  # noqa: E402
from completion_reading import is_refusal  # noqa: E402
from dispatch_lifecycle import ABANDON_GRACE_SECONDS, FALLBACK_DEADLINE_SECONDS, lifecycle_key  # noqa: E402
from ledger_end_line import end_line, end_outcome, end_status  # noqa: E402
from ndjson_io import TORN_TAIL_CLOSED, scan_ndjson_lines  # noqa: E402
from report_lifecycle_mode import _to_utc  # noqa: E402

ANSWERS = [(0, "pass"), (0, "no_contract"), (1, "fail")]  # of verify_claims.py; a traceback exits 1 too
TOP = {"pos": 0, "last": [0, sha256(b"").hexdigest()]}  # last: where the last line read starts, and its hash
MAX_TRIES = 5  # counted before the run, so a crash counts too
WAIT_LIMIT_SECONDS = FALLBACK_DEADLINE_SECONDS + ABANDON_GRACE_SECONDS  # then the sweep ends the attempt itself
KEEP_SECONDS = 30 * 86400  # of a mark; an older end line runs nothing, so no rescan repeats a check
_log = partial(print, sep="\x1f", flush=True)  # a level and a text, for log() of the processor


def _load(path: Path) -> Dict[str, Any]:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"version": 1, **TOP, "since": None, "attempts": {}}
    if doc["version"] != 1 or type(doc["pos"]) is not int or type(doc["since"]) is not int:
        raise ValueError("the state file has an unknown version or shape")
    return doc


def _read_new(ledger: Path, start: str, doc: Dict[str, Any], now: float) -> None:
    """Take every new whole line and move the position past it; a torn last line is not read yet."""
    first, skip, cutoff = doc["since"] is None, 0.0, 0.0
    with ledger.open("rb") as handle:
        handle.seek(doc["last"][0])
        if first:  # what was booked before this processor started is not repaired
            doc["since"], skip = int(now), float(start or "inf")
        elif sha256(handle.read(doc["pos"] - doc["last"][0])).hexdigest() != doc["last"][1]:
            handle.seek(0)
            doc.update(TOP)
            cutoff = max(doc["since"], now - KEEP_SECONDS)  # older lines are from before the first run or the marks
            _log("INFO", "Contract checks: the ledger was compacted or replaced, read again")
        for raw in handle:
            if not raw.endswith(b"\n"):
                break
            old = doc["pos"] < skip
            doc.update(pos=doc["pos"] + len(raw), last=[doc["pos"], sha256(raw).hexdigest()])
            for _, line, record, error, _ in () if old else scan_ndjson_lines(raw):
                if isinstance(record, dict):
                    _take(doc["attempts"], record, cutoff, now)
                elif not line.endswith(TORN_TAIL_CLOSED):  # may be an end line: unreadable is not "nothing there"
                    raise ValueError(f"the ledger line up to byte {doc['pos']} is corrupt: {error or 'no object'}")
    if first:
        _log("INFO", f"Contract checks start at byte {int(min(skip, doc['pos']))} of the ledger")


def _take(attempts: Dict[str, Any], record: Dict[str, Any], cutoff: float, now: float) -> None:
    reported = (record.get("event_type") or record.get("event")) == "report_ingested"
    key, written = lifecycle_key({"attempt": 1, **record}), _to_utc(record.get("timestamp"))
    if key is None or not f"{key[0]}{key[1]}".isprintable():
        return _log("WARN", f"Contract check impossible, unusable ids: {record.get('dispatch_id')!r}") if reported else None
    ends = not is_refusal(record) and end_line([record], *key) is not None
    if not (reported or ends) or (written is not None and written.timestamp() < cutoff):
        return
    entry = attempts.setdefault(json.dumps(key), {"at": now})
    if reported and "closed" not in entry:
        entry.setdefault("reported", now)
    elif "closed" not in entry:  # of two end lines the ledger's own rule picks one
        last = end_line([entry.get("end"), record], *key) or record  # type: ignore[list-item]
        entry["end"] = {k: last.get(k) for k in ("dispatch_id", "attempt", "event_type", "event", "status", "end_state", "timestamp")}


def _decide(entry: Dict[str, Any], now: float) -> Tuple[str, str]:
    """``run``, ``wait``, or the log level to close the attempt with, and the reason."""
    end = entry.get("end")
    if end is None:
        late = now - entry["reported"] > WAIT_LIMIT_SECONDS
        return ("WARN", f"no end line after {WAIT_LIMIT_SECONDS}s") if late else ("wait", "")
    if end_outcome(end) != "success":
        return "INFO" if end_status(end) else "WARN", f"the attempt ended as {end['end_state']!r}"
    ended = _to_utc(end["timestamp"])
    if ended is None or now - ended.timestamp() > KEEP_SECONDS:
        return "WARN", f"the end line is too old or has no time ({end['timestamp']!r})"
    return ("run", "") if entry.get("tries", 0) < MAX_TRIES else ("WARN", f"it failed {MAX_TRIES} times: {entry.get('errors')}")


def _check(script: str, dispatch_id: str, entry: Dict[str, Any]) -> None:
    """Only an answer closes the attempt; an error stays with the entry and is logged once."""
    run = subprocess.run([sys.executable, script, "--dispatch-id", dispatch_id, "--store"], capture_output=True)
    try:
        verdict = json.loads(run.stdout)["verdict"]
    except (ValueError, KeyError, TypeError):
        verdict = None
    error, errors = f"exit code {run.returncode}, verdict {verdict!r}", entry.setdefault("errors", [])
    if (run.returncode, verdict) in ANSWERS:
        entry.clear()
        entry.update(at=time.time(), closed="done")
        _log("WARN" if run.returncode else "INFO", f"CONTRACT RESULT: dispatch={dispatch_id} verdict={verdict}")
    elif error not in errors:
        errors.append(error)
        _log("WARN", f"Contract check failed for dispatch={dispatch_id}: {error}")


def settle(path: Path, script: str, start: str) -> None:
    path.parent.stat()  # a missing state folder is an error; the lock would create it
    with slot_lock(path):
        now, doc, owed = time.time(), _load(path), []
        before = json.dumps(doc)
        _read_new(path.parent / "t0_receipts.ndjson", start, doc, now)
        doc["attempts"] = {k: e for k, e in doc["attempts"].items() if "reported" in e or now - e["at"] <= KEEP_SECONDS}
        for text, entry in [item for item in doc["attempts"].items() if "reported" in item[1]]:  # else a mark or a lone end
            (verdict, reason), (_, dispatch_id, attempt) = _decide(entry, now), json.loads(text)
            if verdict == "run":
                entry["tries"] = entry.get("tries", 0) + 1
                owed.append((dispatch_id, entry))
            elif verdict != "wait":
                doc["attempts"][text] = {"at": now, "closed": reason}
                _log(verdict, f"Contract check dropped for dispatch={dispatch_id} attempt={attempt}: {reason}")
        if json.dumps(doc) != before:  # before any run: a state that cannot be written runs nothing
            atomic_write_text(path, json.dumps(doc))
        for dispatch_id, entry in owed:  # a crash here repeats the check, which only stores one more result file
            _check(script, dispatch_id, entry)
            atomic_write_text(path, json.dumps(doc))


if __name__ == "__main__":
    try:
        settle(Path(sys.argv[1]), *sys.argv[2:])
    except OSError as exc:  # without the random name of a temporary file: the shell warns once per reason
        sys.exit(f"{'ledger' if str(exc.filename).endswith('.ndjson') else 'state file'}: {exc.strerror}")
