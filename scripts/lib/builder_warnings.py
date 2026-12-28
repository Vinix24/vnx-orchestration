"""ADR-112 decision 7 (BS-1, part 3b): the warnings about a waiting builder, shown in live work.

One small file per (project, dispatch, attempt, kind), beside the cancel request. No ``.json``
suffix: the sweep reads every ``*.json`` there as an end intent. Nothing writes a warning yet:
the claude build lane does that in the next part. No clock is read; ``warned_at`` is an argument.
"""
import json
import math
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional

from append_receipt_internals.lifecycle import end_intent_path
from atomic_io import atomic_write_json
from builder_liveness import SHOWN_CHARS, WITHHELD, shown_command
import secret_patterns

SCHEMA = "builder_warning/1"
KINDS = ("deadline", "wait", "unmeasured")
_NAME = re.compile(r"(?P<dispatch>.+)\.(?P<attempt>[1-9]\d*)\.warn-(?P<kind>[^.]+)")


class Listing(NamedTuple):
    folder: Path
    names: tuple
    error: Optional[str]


def _one_line(text: str) -> str:
    """The exact text without white space other than a space and without control characters."""
    return "".join(" " if c.isspace() else c for c in text
                   if c.isspace() or not unicodedata.category(c).startswith("C"))


def _short(text: str) -> str:
    """A text that is no command: one line, masked before it is cut at 200 characters."""
    return secret_patterns.mask(_one_line(text))[:SHOWN_CHARS]


def _command(value: Any) -> Optional[str]:
    """A command as it may be shown. Text that was made here before comes back the same."""
    if value is None or value == WITHHELD:
        return value
    if not isinstance(value, str):
        raise TypeError("a command is text")
    return shown_command(value)[1]


def _whole(value: Any) -> bool:
    return type(value) is int and value >= 1


def _seconds(value: Any) -> bool:
    return value is None or (type(value) in (int, float) and math.isfinite(value) and value >= 0)


def _utc(value: Any) -> datetime:
    """An aware UTC moment from a datetime or its ISO text; anything else raises."""
    moment = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(moment, datetime) or moment.utcoffset() != timedelta(0):
        raise ValueError("not a UTC moment")
    return moment.astimezone(timezone.utc)


def unreadable(reason: str) -> Dict[str, Any]:
    return {"kind": "unreadable", "reason": reason}


def write_warning(state_dir: Any, project_id: str, dispatch_id: str, attempt: int, *, kind: str,
                  number: int, state: str, silence_seconds: Optional[float],
                  age_seconds: Optional[float], waits_on: Optional[str], warned_at: datetime,
                  planned_seconds: Optional[float] = None) -> Path:
    """Replace the warning of this kind whole; ``ValueError`` for a value no reader would accept."""
    path = end_intent_path(state_dir, project_id, dispatch_id, attempt)
    if kind not in KINDS:
        raise ValueError(f"unknown warning kind: {kind!r}")
    if not (_whole(number) and all(map(_seconds, (silence_seconds, age_seconds, planned_seconds)))):
        raise ValueError("number must be 1 or more; times must be finite seconds of 0 or more")
    path = path.with_suffix(f".warn-{kind}")
    atomic_write_json(path, {
        "schema": SCHEMA, "project_id": project_id, "dispatch_id": dispatch_id, "attempt": attempt,
        "kind": kind, "number": number, "state": _short(state), "silence_seconds": silence_seconds,
        "age_seconds": age_seconds, "planned_seconds": planned_seconds,
        "waits_on": _command(waits_on),
        "warned_at": _utc(warned_at).isoformat()})
    return path


def list_warnings(state_dir: Any, project_id: str) -> Listing:
    """One listing of the project's folder; only a folder that does not exist is empty."""
    folder = end_intent_path(state_dir, project_id, "listing", 1).parent
    try:
        return Listing(folder, tuple(p.name for p in folder.iterdir()), None)
    except FileNotFoundError:
        return Listing(folder, (), None)
    except OSError as exc:
        return Listing(folder, (), f"list_failed:{type(exc).__name__}")


def _read_one(path: Path, expected: Dict[str, Any]) -> Dict[str, Any]:
    try:
        if path.is_symlink():
            return unreadable("symlink")
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError:
        return unreadable("read_failed")
    except ValueError:
        return unreadable("not_json")
    try:
        if any(data.get(key) != value or type(data.get(key)) is not type(value)
               for key, value in expected.items()):
            return unreadable("foreign_content")
        times = ("silence_seconds", "age_seconds", "planned_seconds")
        if not (_whole(data["number"]) and all(_seconds(data[k]) for k in times)):
            return unreadable("bad_content")
        return {"kind": data["kind"], "number": data["number"], "state": _short(data["state"]),
                **{k: data[k] for k in times},
                "waits_on": _command(data["waits_on"]),
                "warned_at": _utc(data["warned_at"]).isoformat()}
    except (AttributeError, KeyError, TypeError, ValueError):
        return unreadable("bad_content")


def read_warnings(state_dir: Any, project_id: str, dispatch_id: str, *, since: Optional[datetime] = None,
                  listing: Optional[Listing] = None) -> List[Dict[str, Any]]:
    """The warnings of exactly this dispatch, oldest first; a failed read is an entry, never nothing."""
    end_intent_path(state_dir, project_id, dispatch_id, 1)  # refuses an id that can leave the folder
    listing = listing or list_warnings(state_dir, project_id)
    if listing.error:
        return [unreadable(listing.error)]
    found = []
    for name in sorted(listing.names):
        parts = _NAME.fullmatch(name)
        if not parts or parts["dispatch"] != dispatch_id:
            continue
        if parts["kind"] not in KINDS:
            found.append(unreadable("unknown_kind"))
            continue
        entry = _read_one(listing.folder / name, {
            "schema": SCHEMA, "project_id": project_id, "dispatch_id": dispatch_id,
            "attempt": int(parts["attempt"]), "kind": parts["kind"]})
        if since is None or entry["kind"] == "unreadable" or _utc(entry["warned_at"]) >= since:
            found.append(entry)
    return [e for _, _, e in sorted((e.get("warned_at", ""), i, e) for i, e in enumerate(found))]


def _minutes(seconds: Any) -> str:
    return "an unknown time" if seconds is None else f"{int(seconds // 60)} min"


def _line(dispatch_id: str, warning: Dict[str, Any]) -> str:
    kind = warning["kind"]
    if kind == "unreadable":
        return f"warnings unreadable: {_short(warning['reason'])}"
    if kind == "wait":
        on = f" on {_command(warning['waits_on'])}" if warning["waits_on"] else ""
        text = f"waits {_minutes(warning['silence_seconds'])}{on} (warning {warning['number']})"
    elif kind == "deadline":
        planned = warning["planned_seconds"]
        tail = "past its planned time" if planned is None else f"planned {int(planned // 60)}"
        text = f"runs {_minutes(warning['age_seconds'])}, {tail}"
    elif kind == "unmeasured":
        text = f"silent {_minutes(warning['silence_seconds'])} and cannot be measured"
    else:
        raise ValueError("unknown kind")
    return f'{text}; cancel with: vnx dispatch cancel {_one_line(dispatch_id)} --reason "..."'


def warning_lines(dispatch_id: str, warnings: Any) -> List[str]:
    """One plain line per warning; an entry that cannot be worded says so."""
    if warnings is None:
        return []  # a snapshot built before live work carried warnings
    if not isinstance(warnings, list):
        return ["warnings unreadable: bad_content"]
    lines = []
    for warning in warnings:
        try:
            lines.append(_line(dispatch_id, warning))
        except (AttributeError, KeyError, TypeError, ValueError):
            lines.append("warnings unreadable: bad_content")
    return lines
