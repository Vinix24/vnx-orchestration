"""V-5: which completion hooks a booked report still owes its dispatch attempt.

A ``report_ingested`` line is no outcome (ADR-045 decision 2), so the contract check and the
pattern adoption wait here for the end line of the same (project, dispatch, attempt).
``rp_end_hooks.sh`` runs the hooks; this module only decides. A state file that cannot be
read is a traceback with exit 1 (the shell logs its last line) and is never overwritten.
"""
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

from atomic_io import atomic_write_json, slot_lock  # noqa: E402
from dispatch_lifecycle import ABANDON_GRACE_SECONDS, FALLBACK_DEADLINE_SECONDS, lifecycle_key  # noqa: E402
from ledger_end_line import end_line, end_outcome, end_status  # noqa: E402
from ndjson_io import TORN_TAIL_CLOSED, scan_ndjson_stream  # noqa: E402
from report_lifecycle_mode import _to_utc  # noqa: E402

HOOKS = ("contract", "adoption")
WAIT_LIMIT_SECONDS = FALLBACK_DEADLINE_SECONDS + ABANDON_GRACE_SECONDS  # then the sweep ends the attempt itself
MARK_KEEP_SECONDS = 30 * 86400  # an older end line runs nothing, so a rescan cannot repeat a hook


def _load(path: Path) -> Dict[str, Dict[str, Any]]:
    try:
        return {key: dict(entry) for key, entry in json.loads(path.read_text(encoding="utf-8")).items()}
    except FileNotFoundError:
        return {}


def note(path: Path, receipt: Dict[str, Any], terminal: str, report_path: str) -> None:
    key = lifecycle_key(receipt)
    if key is None or any(ord(c) < 32 for c in f"{key[0]}{key[1]}{terminal}{report_path}"):
        raise ValueError("unusable project_id, dispatch_id, attempt, terminal or report path")
    with slot_lock(path):
        doc = _load(path)
        if json.dumps(key) not in doc:
            doc[json.dumps(key)] = {"terminal": terminal, "report_path": report_path, "noted_at": time.time(), "done": []}
            atomic_write_json(path, doc)


def mark(path: Path, key: str, hook: str) -> None:
    with slot_lock(path):
        doc = _load(path)
        doc[key].update(done=sorted({*doc[key]["done"], hook}), done_at=time.time())
        atomic_write_json(path, doc)


def _ledger_lines(ledger: Path, ids: List[str]) -> Tuple[Dict[str, list], Dict[str, str]]:
    """Per dispatch id its records, and why its part of the ledger cannot be read."""
    records: Dict[str, list] = {did: [] for did in ids}
    errors: Dict[str, str] = {}
    try:
        with ledger.open("rb") as handle:
            wanted = (raw for raw in handle if any(did.encode() in raw for did in ids))
            for _, raw, record, error, torn in scan_ndjson_stream(wanted):  # type: ignore[arg-type]
                for did in (did for did in ids if did.encode() in raw):
                    if isinstance(record, dict):
                        records[did].append(record)
                    elif not torn and not raw.endswith(TORN_TAIL_CLOSED):
                        errors[did] = f"a line of this dispatch is corrupt: {error or 'no object'}"
    except OSError as exc:  # a missing ledger too: the report was booked in it
        errors = dict.fromkeys(ids, f"cannot read the ledger: {exc}")
    return records, errors


def _decide(key: tuple, entry: Dict[str, Any], records: list, now: float) -> Tuple[str, str]:
    """``run``, ``wait``, or the log level to drop the entry with, and the reason."""
    end = end_line(records, *key)
    if end is not None and end_outcome(end) != "success":
        return "INFO" if end_status(end) else "WARN", f"the attempt ended as {end.get('end_state')!r}"
    if end is not None and any(r.get("event_type") == "report_ingested" and lifecycle_key(r) == key for r in records):
        ended = _to_utc(end.get("timestamp"))
        if ended is not None and now - ended.timestamp() <= MARK_KEEP_SECONDS:
            return "run", ""
        return "WARN", f"the end line is too old or has no time ({end.get('timestamp')!r})"
    if now - entry["noted_at"] > WAIT_LIMIT_SECONDS:
        return "WARN", f"no {'end' if end is None else 'report'} line after {WAIT_LIMIT_SECONDS}s"
    return "wait", ""


def due(path: Path) -> List[Tuple[str, ...]]:
    out: List[Tuple[str, ...]] = []
    now = time.time()
    if not path.exists():  # nothing noted; the lock would create a missing state folder
        return out
    with slot_lock(path):
        before = _load(path)
        doc = {k: dict(e) for k, e in before.items()
               if len(e["done"]) < len(HOOKS) or now - e["done_at"] <= MARK_KEEP_SECONDS}
        keys = {k: tuple(json.loads(k)) for k, e in doc.items() if len(e["done"]) < len(HOOKS)}
        ids = sorted({key[1] for key in keys.values()})
        records, errors = _ledger_lines(path.parent / "t0_receipts.ndjson", ids) if ids else ({}, {})
        for text, key in keys.items():
            entry, name = doc[text], f"for dispatch={key[1]} attempt={key[2]}"
            held, error = entry.pop("held", None), errors.get(key[1])
            if error:  # ADR-063: unreadable is not "no end line"; warn once per reason
                entry["held"] = error
                out += [("LOG", "WARN", f"Completion hooks held {name}: {error}")] if held != error else []
                continue
            verdict, reason = _decide(key, entry, records[key[1]], now)
            if verdict == "run":
                out += [("RUN", text, hook, key[1], str(key[2]), entry["terminal"], entry["report_path"])
                        for hook in HOOKS if hook not in entry["done"]]
            elif verdict != "wait":
                del doc[text]
                out.append(("LOG", verdict, f"Completion hooks dropped {name}: {reason}"))
        if out or doc != before:  # also before a run: a file that takes no mark runs no hook
            atomic_write_json(path, doc)
    return out


def main(argv: List[str]) -> None:
    path, command, args = Path(argv[0]) / "receipt_end_hooks.json", argv[1], argv[2:]
    if command != "due":
        return mark(path, *args) if command == "mark" else note(path, json.load(sys.stdin), *args)
    for row in due(path):
        print("\x1f".join(" ".join(field.splitlines()) for field in row))


if __name__ == "__main__":
    main(sys.argv[1:])
