"""The ``overrides`` section of ``receipt_query.py digest``: every override that was used.

Read-only: it opens the traces under one state dir and writes nothing (no lock
file either). A trace that does not exist yet holds no lines. A trace that
cannot be read, holds a torn line or has an unknown shape is named under
``unread``, except an unknown shape from before the cutoff; readable lines are still reported.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

import review_rounds
from receipt_outcome import is_foreign_project

REASON_MAX = 200
B3_LOCK = "b3_cap"
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]+")
_PR_REF = re.compile(r"PR #\d+")


@dataclass
class Override:
    time: Any
    lock: str
    target: str
    reason: str
    by: str
    traces: List[str] = field(default_factory=list)


def _clean(value: Any) -> str:
    return " ".join(_CONTROL.sub(" ", str(value or "")).split())


def _make(time: Any, lock: Any, target: Any, reason: Any, by: Any = "") -> Override:
    return Override(time, _clean(lock), _clean(target), _clean(reason), _clean(by))


def _require(value: Any, kind: type, name: str) -> Any:
    if not isinstance(value, kind):
        raise ValueError(f"{name} is not a {kind.__name__}")
    return value


def _target(record: Dict[str, Any]) -> str:
    pr = record.get("pr_number")
    return f"PR #{pr}" if pr else str(record.get("dispatch_id") or "unknown")


def _waived(rows: Any, time: Any, target: str) -> Iterator[Override]:
    """``waived_guarantees`` rows that a ``VNX_OVERRIDE_*`` brake put there."""
    for row in _require(rows, list, "waived_guarantees"):
        if _require(row, dict, "waived_guarantees row").get("source") == "override":
            reason = row.get("override_reason") or f"{row.get('key')}={row.get('value')}"
            yield _make(time, row.get("feature"), target, reason, row.get("key"))


def _from_merge(receipt: Dict[str, Any]) -> Iterator[Override]:
    time, target = receipt.get("timestamp"), _target(receipt)
    contract = receipt.get("contract_invalid_override")
    if contract is not None:
        _require(contract, dict, "contract_invalid_override")
        yield _make(time, "contract_invalid", target, contract.get("reason"), contract.get("flag"))
    for gate in _require(receipt.get("preflight_gates", []), list, "preflight_gates"):
        _require(gate, dict, "preflight_gates record")
        used = _require(gate.get("overridden"), bool, "overridden")
        repeated = gate.get("gate") == "contract_invalid" and contract is not None
        # A NO-GO with ``overridden`` is a refused override (no reason given): nothing was passed.
        if used and gate.get("verdict") != "NO-GO" and not repeated:
            yield _make(time, gate.get("gate"), target, gate.get("message"))
        yield from _waived(gate.get("waived_guarantees", []), time, target)
    seats = receipt.get("review_seats") or {}
    rounds = _require(seats, dict, "review_seats").get("round_ledger") or {}
    b3 = _require(rounds, dict, "round_ledger").get("override")
    if b3 is not None and _require(b3, dict, "round_ledger.override").get("applied") is not False:
        yield _make(time, B3_LOCK, target, b3.get("reason"), b3.get("carrier"))


def _from_receipt(receipt: Dict[str, Any]) -> Iterator[Override]:
    event = receipt.get("event_type") or receipt.get("event")
    if event == "pr_merged":
        yield from _from_merge(receipt)
    elif event == "review_gate_result" and receipt.get("override_b3") is not None:
        b3 = _require(receipt["override_b3"], dict, "override_b3")
        yield _make(receipt.get("timestamp"), B3_LOCK, _target(receipt), b3.get("reason"), b3.get("carrier"))


def _from_route(record: Dict[str, Any]) -> Iterator[Override]:
    decision = _require(record.get("decision"), dict, "decision")
    yield from _waived(decision.get("waived_guarantees", []), record.get("timestamp"), _target(record))


def _from_sidedoor(record: Dict[str, Any]) -> Iterator[Override]:
    path = _require(record.get("path"), str, "path")
    yield _make(record.get("timestamp"), "sidedoor", path, record.get("reason"))


def _outcome_reader(lock: str) -> Callable[[Dict[str, Any]], Iterator[Override]]:
    def read(record: Dict[str, Any]) -> Iterator[Override]:
        if _require(record.get("outcome"), str, "outcome") == "override":
            yield _make(record.get("ts"), lock, _target(record), record.get("override_reason"))
    return read


def _from_morning(record: Dict[str, Any]) -> Iterator[Override]:
    if _require(record.get("kind"), str, "kind") == "override":
        ref = str(record.get("ref") or "unknown")
        pr = _PR_REF.match(ref)
        yield _make(record.get("ts"), "morning_pause", pr.group() if pr else ref, record.get("reason"))


def _from_audit(record: Dict[str, Any]) -> Iterator[Override]:
    if record.get("override") is not None:
        reason = _require(record["override"], str, "override")
        yield _make(record.get("timestamp"), record.get("check_name"), _target(record), reason,
                    record.get("operator"))


_NDJSON_TRACES: Tuple[Tuple[str, Callable[[Dict[str, Any]], Iterator[Override]]], ...] = (
    ("t0_receipts.ndjson", _from_receipt),
    ("route_decisions.ndjson", _from_route),
    ("sidedoor_overrides.ndjson", _from_sidedoor),
    ("deliverable_predecessor.ndjson", _outcome_reader("predecessor")),
    ("blast_radius.ndjson", _outcome_reader("blast_radius")),
    ("morning_round.ndjson", _from_morning),
    ("governance_audit.ndjson", _from_audit),
    ("../events/governance_audit.ndjson", _from_audit),  # the legacy location
)
_ROUNDS_TRACE = "review_gates/rounds.ndjson"


def _predates(raw: str, cutoff: datetime, *names: str) -> bool:
    """True only for a whole JSON object whose own time can be read and lies before ``cutoff``."""
    try:
        record = _require(json.loads(raw), dict, "line")
    except ValueError:
        return False
    moment = _moment(next((record[name] for name in names if record.get(name)), None))
    return moment is not None and moment < cutoff


def _read_ndjson(text: str, extract, project_id: str, cutoff: datetime) -> Tuple[List[Override], List[str]]:
    found: List[Override] = []
    bad: List[str] = []
    for number, raw in enumerate(text.split("\n"), start=1):
        if not raw.strip():
            continue
        try:
            record = _require(json.loads(raw), dict, "line")
            decision = record.get("decision")
            stamped = decision if "project_id" not in record and isinstance(decision, dict) else record
            if not is_foreign_project(stamped, project_id):
                found.extend(list(extract(record)))
        except ValueError as exc:
            if not _predates(raw, cutoff, "timestamp", "ts"):
                bad.append(f"line {number}: {_clean(exc)[:80]}")
    return found, bad


def _read_rounds(path: Path, text: str, project_id: str, cutoff: datetime) -> Tuple[List[Override], List[str]]:
    ledger = review_rounds.parse_ledger(path, text)
    found = [_make(line.recorded_at, B3_LOCK, f"PR #{line.pr_number}", line.reason, line.set_by)
             for line in ledger.overrides if not is_foreign_project({"project_id": line.project_id}, project_id)]
    rows = text.splitlines()  # the split ``parse_ledger`` numbers its lines by
    return found, [f"line {item.number}: {_clean(item.error)[:80]}" for item in ledger.bad
                   if not _predates(rows[item.number - 1], cutoff, "recorded_at")]


def _read_trace(path: Path, extract, project_id: str, cutoff: datetime) -> Tuple[List[Override], str]:
    """The overrides of one trace and, when it was not read whole, why (``""`` when it was)."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return [], ""
    except (OSError, UnicodeDecodeError) as exc:
        return [], f"cannot be read ({type(exc).__name__})"
    found, bad = (_read_rounds(path, text, project_id, cutoff) if extract is None
                  else _read_ndjson(text, extract, project_id, cutoff))
    why = f"{len(bad)} line(s) not read, first {bad[0]}" if bad else ""
    return found, why


def _moment(value: Any) -> Optional[datetime]:
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _same(a: Override, b: Override) -> bool:
    """One override seen twice. A merge record holds the reason inside its message, hence containment."""
    if (a.lock, a.target) != (b.lock, b.target):
        return False
    if a.reason != b.reason and not (a.reason and b.reason and (a.reason in b.reason or b.reason in a.reason)):
        return False
    return b.traces[0] not in a.traces or _moment(a.time) == _moment(b.time)


def _merge(found: List[Override]) -> List[Override]:
    merged: List[Override] = []
    for item in found:
        first = next((kept for kept in merged if _same(kept, item)), None)
        if first is None:
            merged.append(item)
            continue
        first.traces += [name for name in item.traces if name not in first.traces]
        first.by = first.by or item.by
        first.reason = item.reason if len(item.reason) < len(first.reason) else first.reason
    return merged


def collect_overrides(state_dir: Path, *, cutoff: datetime, project_id: str) -> Dict[str, Any]:
    """The overrides used since ``cutoff``, newest first. One without a readable time is kept."""
    state_dir = Path(state_dir)
    traces = _NDJSON_TRACES + ((_ROUNDS_TRACE, None),)
    found: List[Override] = []
    unread: List[Dict[str, str]] = []
    for name, extract in traces:
        items, why = _read_trace(state_dir / name, extract, project_id, cutoff)
        if why:
            unread.append({"trace": name, "why": why})
        for item in items:
            moment = _moment(item.time)
            if moment is None or moment >= cutoff:
                item.traces = [name]
                found.append(item)
    newest = datetime.max.replace(tzinfo=timezone.utc)  # an unknown time sorts on top
    stamped = sorted(((_moment(item.time) or newest, -n, item) for n, item in enumerate(found)), reverse=True)
    lines = [{"time": _clean(item.time) or "unknown", "lock": item.lock, "target": item.target,
              "by": item.by, "reason": item.reason[:REASON_MAX], "traces": item.traces} for item in _merge([row[2] for row in stamped])]
    return {"lines": lines, "traces_read": len(traces) - len(unread), "traces_total": len(traces),
            "unread": unread}


def render_text(section: Dict[str, Any]) -> str:
    read = f"{section['traces_read']} of {section['traces_total']} traces read"
    if section["lines"]:
        out = [f"  overrides ({len(section['lines'])}, {read}):"]
    elif section["unread"]:
        out = [f"  overrides: none found, but the answer is incomplete ({read})"]
    else:
        out = [f"  overrides: none used ({read})"]
    for line in section["lines"]:
        by = f" by {line['by']}" if line["by"] else ""
        out.append(f"    {line['time']} {line['lock']} {line['target']}{by}: {line['reason'] or '(no reason)'}")
    out += [f"    UNREAD {item['trace']}: {item['why']}" for item in section["unread"]]
    return "\n".join(out)
