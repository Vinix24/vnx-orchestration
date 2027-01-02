"""The obligation runner's wait for another seat: ``VNX_GATE_OBLIGATION_AFTER_GATE``.

The key names one review gate. While that gate has no pass on the head of a pull request,
``gate_obligation_runner`` starts no review by another review peer. This module reads the value
and writes the texts; the runner looks up the verdict. The merge door asks for the same seats.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

_LOG = logging.getLogger(__name__)

AFTER_GATE_KEY = "VNX_GATE_OBLIGATION_AFTER_GATE"


def named_gate(read: Callable[[], Optional[str]], state_dir: Path, project_id: Optional[str] = None) -> str:
    """The gate the key names, or ``""`` (off).

    A value that is no review seat of the project of the store at ``state_dir`` (no pass of it is
    ever asked for), seats that cannot be read, or a value that ``read`` cannot give, is off with
    one WARNING: a broken setting never holds a review back.
    """
    from dispatch_spec import ReviewGateConfigError  # a stack or profile nobody can read

    value = ""
    try:
        value = str(read() or "").strip()
        if not value:
            return ""
        seats = _seats_of_store(state_dir, project_id)
        if value not in seats:
            raise ValueError(f"no review seat of this project, its seats: {', '.join(seats) or 'none'}")
    except (TypeError, ValueError, ReviewGateConfigError) as exc:
        _LOG.warning("%s=%r unusable (%s), no review waits for another gate", AFTER_GATE_KEY, value, exc)
        return ""
    return value


def _seats_of_store(state_dir: Path, project_id: Optional[str]) -> Tuple[str, ...]:
    """The review seats of the project of the store at ``state_dir``; ValueError when a read fails."""
    import config_runtime
    import config_store_db
    import gate_profile
    from review_seats import REVIEW_STACK_KEY, classify_stack

    read_row = config_store_db.make_db_resolver(lambda _pid: state_dir, raise_on_error=True)
    failed = []

    def resolver(pid: Optional[str], key: str) -> Optional[str]:
        try:
            return read_row(pid, key)
        except Exception as exc:  # the profile readers take a raise as "no row": keep it
            failed.append(f"{key}: {type(exc).__name__}")
            raise

    project_id = config_runtime._resolve_project_id(state_dir, project_id)
    resolution = gate_profile.resolve(project_id, resolver=resolver)
    names, _source = gate_profile.review_stack(project_id, resolution, resolver)
    if failed:
        raise ValueError(f"the review seats cannot be read ({failed[0]})")
    return classify_stack(names, origin=REVIEW_STACK_KEY, value=",".join(names))[0]


def must_wait_for(named: str, gate: str) -> bool:
    """Whether a review by ``gate`` needs a pass of ``named`` first."""
    from review_seats import review_peer_gates

    return bool(named) and gate != named and gate in review_peer_gates()


def wait_text(
    named: str, pr_number: int, head: str, lookup: Dict[str, Any], exhausted: Optional[Dict[str, Any]] = None,
) -> str:
    """Why the review waits, for a ``lookup`` (``_fulfilling_result``) that holds no pass of ``named``.

    ``exhausted`` is the record that says ``named`` has no reader left. Only one about ``head``
    replaces the command, which would be refused again.
    """
    import no_reader_left

    where = f"PR #{pr_number} head {head[:8] or 'unknown'}"
    if lookup["kind"] == "found":
        return f"{where} was rejected by {named}: the review waits for a new head ({AFTER_GATE_KEY})"
    if lookup["kind"] != "absent":
        return f"{where} waits for {named} ({AFTER_GATE_KEY}), whose verdict is not settled: {lookup.get('detail')}"
    if exhausted is not None and no_reader_left.binding(exhausted, head) == "match":
        return (f"{where} waits for a pass of {named} ({AFTER_GATE_KEY}), which has no reader left: "
                f"{no_reader_left.text(exhausted, named, pr_number, head)}")
    from pr_readiness import GATE_COST

    return (f"{where} has no verdict of {named} yet: the review waits for its pass ({AFTER_GATE_KEY}). "
            f"Ask for that reading with: {GATE_COST[named].describe(pr_number, head)}")


def _setting_of_store(state_dir: Path, project_id: Optional[str]) -> Optional[str]:
    """The key for the store at ``state_dir``, without rebinding the process's own config store."""
    import config_registry
    import config_runtime
    import config_store_db

    resolver = config_store_db.make_db_resolver(lambda _pid: state_dir, raise_on_error=True)
    value, source = config_registry.resolve_with_source(
        AFTER_GATE_KEY, config_runtime._resolve_project_id(state_dir, project_id), resolver,
        use_default_resolver=False, strict_resolver=True,
    )
    if source in config_registry.ERROR_SOURCES:
        raise ValueError(source)
    return value


def seat_hint(scope: Any, seat: str, seated: Dict[str, Any]) -> str:
    """The sentence behind an empty ``seat`` while the runner waits for the named gate, else ``""``.

    ``scope`` and ``seated`` are those of ``review_seat_evaluation``. A failure is logged and adds nothing.
    """
    from gate_status import has_complete_evidence, is_pass

    try:
        state_dir = Path(scope.results_dir).parent.parent
        named = named_gate(lambda: _setting_of_store(state_dir, scope.project_id), state_dir, scope.project_id)
        entry = seated.get(named)
        passed = entry is not None and is_pass(entry.record)[0] and has_complete_evidence(entry.record)
        if passed or not must_wait_for(named, seat):
            return ""
    except Exception as exc:
        _LOG.warning("%s: no hint for seat %s (%s: %s)", AFTER_GATE_KEY, seat, type(exc).__name__, exc)
        return ""
    return f"the obligation runner starts {seat} only after a pass of {named} on this head ({AFTER_GATE_KEY})"
