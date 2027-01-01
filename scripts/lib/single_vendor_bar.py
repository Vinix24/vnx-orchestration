"""single_vendor_bar.py: may one vendor read a security path twice? Only a measurement says so (ADR-131, decision 8).

``read`` answers from ``configs/single_vendor_bar.json``, which a person writes through a pull request.
``compare`` makes the measurement from the records of the calibration set (ADR-103). Neither writes anything.
"""
from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

COUNTS = ("cases", "stack_caught", "seat2_caught")
ENTRY_KEYS = {"set_digest", *COUNTS, "models", "decision"}
OPEN = "fill in:"  # a text that starts with this was left open by ``proposed_entry``; ``read`` refuses it
MET, NOT_MET, NO_RESULT = "met", "not_met", "no_result"


@dataclass(frozen=True)
class Bar:
    met: bool
    reason: Optional[str]  # a code of ADR-131, None when met
    models: Tuple[str, ...] = ()  # the models that were measured, empty when there is no readable entry


@dataclass(frozen=True)
class Comparison:
    set_digest: str
    total: int  # cases in the set
    cases: Optional[int]  # cases that both sides completed; the counts are None when nothing was counted
    stack_caught: Optional[int]
    seat2_caught: Optional[int]
    open_findings: Optional[int]  # candidates that a person has to read first
    result: str  # MET, NOT_MET or NO_RESULT
    reason: Optional[str] = None  # why there is no result


def _unique(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    found = dict(pairs)
    if len(found) != len(pairs):
        raise ValueError("a key stands twice")
    return found


def _no_constant(name: str) -> None:
    raise ValueError(f"{name} is no JSON")


def _filled(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and not value.strip().casefold().startswith(OPEN)


def _entry_valid(entry: Any) -> bool:
    if not isinstance(entry, dict) or set(entry) != ENTRY_KEYS:
        return False
    if not all(type(entry[key]) is int and entry[key] >= 0 for key in COUNTS):  # True is no number
        return False
    models = entry["models"]
    return (1 <= entry["cases"] >= max(entry["stack_caught"], entry["seat2_caught"])
            and _filled(entry["set_digest"]) and _filled(entry["decision"])
            and isinstance(models, list) and bool(models) and all(map(_filled, models))
            and len({model.strip() for model in models}) == len(models))


def read(vendor: str, *, set_digest: str, config: Path) -> Bar:
    """Whether ``vendor`` is above the bar on the set with ``set_digest``. The content of the file never raises.

    The caller compares ``models`` with the models of its own seats: a measurement of one model says
    nothing about another, so ``met`` alone is not enough.
    """
    try:
        document = json.loads(Path(config).read_bytes().decode("utf-8"), object_pairs_hook=_unique,
                              parse_constant=_no_constant)
    except FileNotFoundError:
        return Bar(False, "bar_missing")
    except (OSError, ValueError, RecursionError):
        return Bar(False, "bar_unreadable")
    if isinstance(document, dict) and vendor not in document:
        return Bar(False, "bar_missing")
    if not isinstance(document, dict) or not _entry_valid(entry := document[vendor]):
        return Bar(False, "bar_unreadable")
    models = tuple(entry["models"])
    if entry["set_digest"] != set_digest:
        return Bar(False, "bar_other_set", models)
    if entry["seat2_caught"] == 0 or entry["stack_caught"] < entry["seat2_caught"]:
        return Bar(False, "bar_not_met", models)
    return Bar(True, None, models)


def _current_set(root: Path, rcr, rcs) -> Tuple[str, int]:
    """(digest, number of cases) of the set that CURRENT names; a set that differs from its lock refuses."""
    try:
        version = rcs._current(root)
        folder = root / rcs.SET_DIR / f"v{version}"
        cases, lock = rcs._load(folder / "cases.json"), rcs._load(folder / "lock.json")
        if not isinstance(lock, dict):
            raise rcs.SetError("lock.json is no object")
        rcs._check_hashes(cases, lock, version)
    except rcs.SetError:
        raise rcr.Refused("set_drift") from None
    return lock["set_digest"], len(cases)


def _first_repeats(records: List[dict]) -> Tuple[Dict[Tuple[str, str], dict], bool]:
    """((seat, case) -> its first completed record of repeat 1, whether every record names a seat and a repeat).

    A claim that a person released can give a second record of one repeat: that is a second chance, so it is left out.
    """
    first: Dict[Tuple[str, str], dict] = {}
    placed = True
    for record in records:
        seat, repeat = record["seat"], record["repeat"]
        if not isinstance(seat, str) or type(repeat) is not int or repeat < 1:
            placed = False
        elif repeat == 1:
            first.setdefault((seat, record["case_id"]), record)
    return first, placed


def _completed(first: Dict[Tuple[str, str], dict], seats: Sequence[str]) -> Dict[str, List[dict]]:
    """case -> the record of each seat, for the cases that every one of ``seats`` completed."""
    return {case: [first[seat, case] for seat in seats] for case in {case for _, case in first}
            if all((seat, case) in first for seat in seats)}


def _caught(records: List[dict]) -> bool:
    return any(record.get("detected") is True for record in records)


def _open(records: List[dict]) -> int:
    """Unread candidates that could still turn this case into a caught one."""
    return 0 if _caught(records) else sum(finding["status"] == "candidate" for record in records for finding in record["findings"])


def compare(state_dir: Path, root: Path, month: str, *, stack: Sequence[str], seat2: str) -> Comparison:
    """The seats of ``stack`` together against ``seat2``, on the current set in ``month``, repeat 1 only.

    ``no_result`` has a reason: ``stack_invalid``, ``record_unscored``, ``too_few_completed`` (fewer than
    80% of the cases were completed by both sides), ``findings_open`` or ``seat2_caught_nothing``. Raises
    ``review_calibration_run.Refused`` when the set or a ledger cannot be read.
    """
    scripts = str(Path(__file__).resolve().parents[1])
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import review_calibration_score as scorer  # here, because ``read`` works without the calibration

    set_digest, total = _current_set(Path(root), scorer.rcr, scorer.rcs)
    if not stack or not all(stack) or len(set(stack)) != len(stack) or seat2 in stack:
        return Comparison(set_digest, total, None, None, None, None, NO_RESULT, "stack_invalid")
    report = scorer.build_report(Path(state_dir), Path(root), month)
    first, placed = _first_repeats([record for record in report["records"]
                                    if (record["dataset_digest"], record["month"]) == (set_digest, month)])
    ours, theirs = _completed(first, stack), _completed(first, [seat2])
    shared = ours.keys() & theirs.keys()
    stack_caught, seat2_caught = (sum(_caught(side[case]) for case in shared) for side in (ours, theirs))
    open_findings = sum(_open(side[case]) for side in (ours, theirs) for case in shared)
    reason = next((code for code, holds in (
        ("record_unscored", report["unscored"] or not placed),
        ("too_few_completed", len(shared) * 5 < total * 4),
        ("findings_open", open_findings), ("seat2_caught_nothing", seat2_caught == 0)) if holds), None)
    result = NO_RESULT if reason else MET if stack_caught >= seat2_caught else NOT_MET
    return Comparison(set_digest, total, len(shared), stack_caught, seat2_caught, open_findings, result, reason)


def proposed_entry(comparison: Comparison) -> Dict[str, Any]:
    """The entry of a vendor with the measured numbers. ``read`` refuses it until a person fills in the rest."""
    return {"set_digest": comparison.set_digest, **{key: getattr(comparison, key) for key in COUNTS},
            "models": [f"{OPEN} the model of each seat of the stack"],
            "decision": f"{OPEN} the decision of a person"}
