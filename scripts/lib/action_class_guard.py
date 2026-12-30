"""What became weaker between two registers of action classes (ADR-118 decision 2). Pure: no git and no file."""

from __future__ import annotations

from typing import List, Optional, Tuple

from action_classes import Register, Row

_STEPS = ("log", "rule", "operator")  # from low to high; any other gate is another door and not a step


def _gate_change(old: str, new: str) -> Optional[str]:
    if old == new:
        return None
    if old not in _STEPS or new not in _STEPS:
        return "another door"
    return "lower class" if _STEPS.index(new) < _STEPS.index(old) else None


def _row_changes(base: Register, head: Register, new: Row) -> List[str]:
    old = base.actions.get(new.action)
    opened = ["newly opened"] if new.open and not (old and old.open) else []
    if old is None:
        return opened  # a new closed row lets nothing through; opening it later is a finding
    gate = _gate_change(base.classes[old.action_class], head.classes[new.action_class])
    return ([gate] if gate else []) + opened + [
        f"added data class {name}" for name in sorted(set(new.data_classes) - set(old.data_classes))
    ] + (["dropped account check"] if old.account_check and not new.account_check else [])


def lowered(base: Optional[Register], head: Register) -> Tuple[str, ...]:
    """One line per change that makes ``head`` weaker than ``base``, the register at the merge base.

    A row may change when it carries a decision id that no row of ``base`` has; the id counts for that row only.
    A removed action and a class with another gate have no row that can carry an id, so they are always a finding.
    Lifting one of those takes a change of this guard itself. A stricter change is no finding.
    ``base`` is None when the merge base has no register. Main has one since #3614, so that is a finding too."""
    if base is None:
        return ("register: missing at the merge base",)
    found = [f"class {name}: another gate" for name in sorted({*base.classes, *head.classes})
             if base.classes.get(name) != head.classes.get(name)]
    found += [f"{name}: removed" for name in sorted(base.actions.keys() - head.actions.keys())]
    used = {row.decision for row in base.actions.values()}
    for name, new in sorted(head.actions.items()):
        if new.decision is None or new.decision in used:
            found += [f"{name}: {change}" for change in _row_changes(base, head, new)]
    return tuple(found)
