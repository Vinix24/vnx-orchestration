"""Which reviewer fills which review seat on one PR head (OI-2058 merge side, reparatiegolf R5b).

R5a (``review_seats``) decides which seats a review needs and gives every seat
its own reviewer when the review is requested. This module is the other half:
for one PR head it answers which record fills each seat, which seats are still
unfilled (and which reviewers could fill them), and whether any reviewer on the
head blocks. Every evaluator asks this module and none of them derives a seat on
its own:

- the merge door: ``closure_verifier.check_review_gate_for_merge``, called by
  ``pr_merge._run_review_gate``;
- the summary check ``vnx-gate/review``: ``forge_gate_publisher.review_verdict``;
- ``vnx pr-ready``: ``pr_readiness.collect_gate_evidence``;
- track closure of a PR merged under this rule:
  ``closure_verifier._validate_review_evidence``;
- ``t0_gate_enforcement`` (``gate_enforcement_verify``) and the governance
  enforcer, through :func:`seat_for`; the enforcer also asks
  :func:`rejections_on_head` before it credits a seat.

**Which seats are required.** The project's configured stack: the
``review_seats`` that a request on this head recorded with ``source=config``
(the latest one), else a fresh ``review_seats.resolve_review_seats()`` for the
project. A request with ``source=explicit`` never narrows that set. The T0
requests one seat at a time (``--review-stack codex_gate``, then
``--review-stack kimi_gate``), and each of those records names one seat. When
the recorded stack and a fresh resolution differ, the recorded one wins (plan
acceptance (b)) and the evaluation says so in ``note``.

**The risk class narrows the stack (R3b, ADR-008 amendment 2026-10-23).**
:func:`seats_for_risk` is the one rule: the first seat of the stack at ``low``
and ``medium``, every seat at ``high`` and ``critical``. The class is the one
of the head under evaluation (``review_risk_class.merge_head_risk_class``: the
PR diff against its merge base with the PR's own base branch, read after a
fetch, fail-closed to ``high``), looked up here so the door, ``vnx-gate/review``
and ``vnx pr-ready`` read the same class. Each of them passes the base it read
from the PR (``baseRefName``) as ``base_branch``; without one the class is
``high``, never the class against ``main``. A seat list a caller names
(``seats=``) keeps every seat at every class, and a merge record under the
older :data:`SEAT_RULE` is judged without a class (``by_risk=False``).

**One key switches the rule (track ``tweede-stoel-op-signaal``, PR 4).**
:func:`active_seat_rule` reads ``VNX_REVIEW_SEAT_RULE`` through the same
``config_runtime`` path as the stack: unset or ``first_seat_or_every_seat_by_risk``
keep :func:`seats_for_risk`, ``first_seat_or_every_seat_on_signal`` narrows a
resolved stack with :func:`seats_for_signals`, and an unknown value fails
closed to the risk rule and is recorded by name. A receipt is judged under the
rule its own record names, never under the key.

**A takeover that fully fills seat 1 (OI-2701).** A takeover of seat 1 keeps
every seat, unless :func:`approved_full_fill_pairs` (``VNX_REVIEW_TAKEOVER_FULL_FILL``,
empty by default) approves its ``gate:model``: see :func:`takeover_full_fill`.

**Which seat a record answers for** (:func:`seat_for`). The ``seat`` its own
request on this head states (stamped since R5a), else ``takeover_path[0]``
(the seat the takeover walk started from), else its own gate.
``takeover_from`` is never read: it names the last hop, not the seat. One
record answers for one seat, so a takeover record never also fills its own
gate's seat.

**When a seat is filled.** A completed record on this exact head with zero
blocking findings and complete evidence (``contract_hash``, ``report_path``,
the report on disk, no contradiction), judged by the merge door's own chain
(``closure_verifier._merge_door_record_verdict``). The evidence routes are the
closure verifier's own: the seat's own record, a successor that answers for
the seat, the OI-1719 obligation booking, and the OI-1624/OI-1642 independent
peer for a confirmed absence (also after an OI-1851 partial review, which
itself fills no seat). A reviewer fills at most one seat: the booking and the
peer route only accept a reviewer that no other seat counts. Every route hands
back the exact record it accepted (``evidence_record``), and that record is
the seat's evidence (:class:`SeatFill`): track closure, ``vnx-gate/review`` and
``vnx pr-ready`` never look the reviewer up a second time.

**Blocking always blocks.** A record on the head from a review peer rejects
it when its decided verdict is FAIL, or when its report on disk carries a FAIL
verdict or a blocking finding, whatever its JSON says (:func:`report_rejects`:
invariant 7 of the merge door, read with the door's own reader). That holds for
every review peer, inside or outside the required seats, the declared gate
included, and a rejection refuses the merge whatever the other seats say.
Every in-scope record of a peer on the head is read for it, not only the one
that fills a seat (OI-2113: an outage in the contract-named file hid a FAIL in
the legacy file beside it). A record that is only incomplete (no report on
disk) is no rejection: it fills no seat and does not block on its own.

**A PASS counts only when the round ledger counted it** (R1,
:func:`counted_fill`). In a store that keeps ``review_gates/rounds.ndjson``, a
filled seat stays filled only when its PASS has its line there, for this head
and the seat it was given in. A PR that is not opened in the ledger (reviewed
before R1, or verdicts booked without a gate request) fills no seat until
``vnx review rounds open --pr N --reason``; a ledger that is unreadable for it,
and a ledger path that is no regular file, fill no seat until the operator sets
the file aside. The codex seat of a PR at the B3 cap is not filled unless the
door's ``--override-b3`` gives a reason. Rejections are not counted against the
ledger: blocking always blocks.

BILLING SAFETY: no Anthropic SDK, no network, no subprocess. Only the standard
library is imported at module level: ``gate_enforcement_verify`` is copied into
the enforcement sandbox with this one module beside it. Everything the merge
side needs (``closure_verifier``, ``gate_status``, ``review_seats``,
``config_runtime``) is imported inside the function that uses it.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

REVIEW_STACK_KEY = "VNX_DEFAULT_REVIEW_STACK"
REVIEW_STACK_OVERRIDE_KEY = "VNX_OVERRIDE_DEFAULT_REVIEW_STACK"
TAKEOVER_CHAIN_KEY = "VNX_REVIEW_GATE_TAKEOVER_CHAIN"
#: The one key that switches the seat rule (track ``tweede-stoel-op-signaal``, PR 4).
SEAT_RULE_KEY = "VNX_REVIEW_SEAT_RULE"
#: The ``gate:model`` reviewers whose takeover of seat 1 counts as seat 1 (OI-2701).
TAKEOVER_FULL_FILL_KEY = "VNX_REVIEW_TAKEOVER_FULL_FILL"
#: The signals this project switches off under the signal rule; empty (the default) switches nothing off.
SIGNALS_OFF_KEY = "VNX_REVIEW_SIGNALS_OFF"
#: The only signals that may be switched off (operator decision 2026-12-29): neither says anything about risk.
SWITCHABLE_SIGNALS = ("sample", "real_warning")

logger = logging.getLogger(__name__)

#: The rule a merge record was judged under. Its presence on a ``pr_merged``
#: receipt is how track closure tells a PR merged under the seat rule from one
#: merged before it (``closure_verifier._validate_review_evidence``).
SEAT_RULE = "every_seat_distinct_reviewer"
#: The rule of a merge judged since R3b: the seats :func:`seats_for_risk` gives
#: for the class of the merged head. A merge record under :data:`SEAT_RULE`
#: keeps being judged by that older rule.
RISK_SEAT_RULE = "first_seat_or_every_seat_by_risk"
#: The rule of the signal seat (track ``tweede-stoel-op-signaal``, PR 2): after
#: a clean PASS of seat 1, seat 2 is asked only when a signal fires; an
#: ``UNKNOWN`` field, no outcome or a FAIL requires every seat. PR 2 computes it
#: in shadow only (``pr_merge`` records the outcome, decides by RISK_SEAT_RULE).
SIGNAL_SEAT_RULE = "first_seat_or_every_seat_on_signal"

#: The classes at which only the first seat of the stack is required. Every
#: other value, an unknown one or none at all included, requires every seat.
_FIRST_SEAT_CLASSES = frozenset({"low", "medium"})

#: The value every contract field of :class:`SeatSignalInput` carries when its
#: source could not be read. It is never read as zero, ``False`` or "no signal".
UNKNOWN = "unknown"

#: The fixed names of the signals that ask the second seat (plan, Approach 1-5).
#: ``caller_escalation`` (OI-2697) fires when the caller asked for a class above the derived one.
SIGNAL_NAMES = ("real_warning", "security_path", "schema", "irreversible", "sample", "caller_escalation")


@dataclass(frozen=True)
class ActiveSeatRule:
    """The rule :data:`SEAT_RULE_KEY` names now, the raw value, and whether it was understood.

    ``rule`` is the rule to decide by (fail-closed to :data:`RISK_SEAT_RULE` for
    every value nobody understands), ``value`` is the configured value verbatim
    so a record can name an unknown one, and ``recognised`` is False exactly for
    that unknown value.
    """

    rule: str
    value: str
    recognised: bool


def active_seat_rule() -> ActiveSeatRule:
    """The seat rule this project's key names (the one reader of :data:`SEAT_RULE_KEY`).

    Read through ``config_runtime.get``, never a second config reader. Only the
    door calls this; closure and enforcement judge a receipt under the rule its
    own record names.
    """
    import config_runtime

    raw = config_runtime.get(SEAT_RULE_KEY)
    value = (raw or "").strip()
    if value == SIGNAL_SEAT_RULE:
        return ActiveSeatRule(SIGNAL_SEAT_RULE, value, True)
    if value in ("", RISK_SEAT_RULE):
        return ActiveSeatRule(RISK_SEAT_RULE, value, True)
    logger.warning(
        "review seat rule: %s=%r is not a known rule; keeping %s (fail-closed)",
        SEAT_RULE_KEY, raw, RISK_SEAT_RULE,
    )
    return ActiveSeatRule(RISK_SEAT_RULE, value, False)


def switched_off_signals() -> Tuple[str, ...]:
    """The signals :data:`SIGNALS_OFF_KEY` switches off, read through ``config_runtime.get``.

    A comma-separated list; spaces, capitals and a double name do no harm. A name
    outside :data:`SWITCHABLE_SIGNALS` switches nothing off and is logged.
    """
    import config_runtime

    raw = config_runtime.get(SIGNALS_OFF_KEY)
    names = [part.strip().lower() for part in (raw or "").split(",") if part.strip()]
    for name in dict.fromkeys(names):
        if name not in SWITCHABLE_SIGNALS:
            logger.warning("review signals: %s names %r, which cannot be switched off; ignored (fail-closed)",
                           SIGNALS_OFF_KEY, name)
    return tuple(name for name in SWITCHABLE_SIGNALS if name in names)


def approved_full_fill_pairs() -> Tuple[Tuple[str, str], ...]:
    """The ``(gate, model)`` pairs :data:`TAKEOVER_FULL_FILL_KEY` approves, read through ``config_runtime.get``."""
    import config_runtime

    return parse_full_fill_pairs(config_runtime.get(TAKEOVER_FULL_FILL_KEY))


def parse_full_fill_pairs(raw: Any) -> Tuple[Tuple[str, str], ...]:
    """The pairs of a comma-separated ``gate:model`` list. Unset (``None``, ``""``) approves nobody; an entry
    without exactly one ``:`` and a non-empty gate and model is logged and approves nobody (fail-closed)."""
    pairs: List[Tuple[str, str]] = []
    for entry in (raw if isinstance(raw, str) else "").split(","):
        gate, _sep, model = (part.strip() for part in entry.partition(":"))
        if not entry.strip():
            continue  # an empty entry (a trailing comma) names nobody
        if entry.count(":") != 1 or not gate or not model:
            logger.warning("review takeover full fill: %s entry %r is not gate:model; it approves nobody (fail-closed)",
                           TAKEOVER_FULL_FILL_KEY, entry)
            continue
        pairs.append((gate, model))
    return tuple(pairs)


_KNOWN_CLASSES = frozenset({"low", "medium", "high", "critical"})
_CLASS_RANK = {"low": 0, "medium": 1, "high": 2, "critical": 3}
_PASS = "pass"
_FAIL = "fail"
_SAMPLE_MODULUS = 5
_SHA40 = re.compile(r"[0-9a-fA-F]{40}")

SOURCE_RECORDED = "config"
SOURCE_FRESH = "config_fresh"
SOURCE_EXPLICIT = "explicit"
SOURCE_MERGE_RECORD = "merge_record"

ROUTE_DIRECT = "direct"
ROUTE_TAKEOVER = "takeover"
ROUTE_BOOKING = "takeover_booking"
ROUTE_PEER = "independent_peer"
#: The codex seat filled by a standing ``mergen-met-OI`` verdict (R2c, RG-4).
ROUTE_MERGE_WITH_OI = "merge_with_oi"

HOW_STATED = "stated"
HOW_TAKEOVER = "takeover_path"
HOW_OWN = "own_gate"
HOW_UNKNOWN = "unknown"

_GLOB_UNSAFE_CHARS = frozenset("*?[]")


# ---------------------------------------------------------------------------
# Record -> seat. Standard library only: gate_enforcement_verify uses these.
# ---------------------------------------------------------------------------


def takeover_origin(takeover_path: Any) -> str:
    """The seat a takeover walk started from: the gate of its first hop, or ``""``.

    The first hop that names a gate, the same hop list ``gate_enforcement_verify``
    reads. A later hop is a reviewer the walk passed over, never the seat.
    """
    if not isinstance(takeover_path, list):
        return ""
    for hop in takeover_path:
        if isinstance(hop, dict) and hop.get("gate"):
            return str(hop["gate"]).strip()
    return ""


def seat_for(gate: str, *, stated: str = "", takeover_path: Any = None) -> str:
    """The one seat a reviewer's record answers for.

    ``stated`` is the ``seat`` its own request states (R5a); it wins. Without
    one, ``takeover_path[0]`` names the seat a takeover read, and a record that
    is neither answers for its own gate.
    """
    stated = (stated or "").strip()
    if stated:
        return stated
    return takeover_origin(takeover_path) or gate


def _load_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def requests_dir_for(results_dir: Path) -> Path:
    """``review_gates/requests`` beside ``review_gates/results``: the slot the request handler writes."""
    return Path(results_dir).parent / "requests"


def on_head(record: Dict[str, Any], head_sha: Optional[str]) -> bool:
    """Three answers, as ``closure_verifier._matches_required_field``: ``None`` asks for no head,
    ``""`` is a head nobody could resolve (nothing matches), a value must be the record's ``commit_sha``."""
    if head_sha is None:
        return True
    return bool(head_sha) and str(record.get("commit_sha") or "").strip() == head_sha


def _pr_matches(record: Dict[str, Any], pr_id: str) -> bool:
    """A request names its PR by ``pr_id`` or ``pr_number``; the file name already does.

    A record that names a PR must name this one by at least one of the two.
    """
    named = [str(record[key]) for key in ("pr_id", "pr_number") if record.get(key) not in (None, "")]
    return not named or pr_id in named


def _request_paths(requests_dir: Path, pr_id: str, gate: str) -> List[Path]:
    slug = pr_id.lower().replace("-", "")
    return [requests_dir / f"{slug}-{gate}-contract.json", requests_dir / f"pr-{pr_id}-{gate}.json"]


def read_request(requests_dir: Path, pr_id: str, gate: str) -> Optional[Dict[str, Any]]:
    """The request record of ``gate`` for ``pr_id`` (either file convention), or ``None``.

    An offline test run is no request on this PR, read with the fabric's one
    test-run predicate (``gate_status.is_test_run_record``, OI-2113).
    """
    from gate_status import is_test_run_record

    for path in _request_paths(Path(requests_dir), pr_id, gate):
        if not path.is_file():
            continue
        record = _load_json(path)
        if record is None or is_test_run_record(record):
            continue
        if (record.get("gate") or gate) == gate and _pr_matches(record, pr_id):
            return record
    return None


def request_unreadable(requests_dir: Path, pr_id: str, gate: str) -> bool:
    """Is a request record of ``gate`` on disk that is no JSON object? :func:`read_request` answers ``None`` for
    that and for no record at all; a caller that would act on the absence asks this first."""
    return any(path.is_file() and _load_json(path) is None for path in _request_paths(Path(requests_dir), pr_id, gate))


def stated_seat(requests_dir: Path, pr_id: str, gate: str, head_sha: Optional[str]) -> str:
    """The ``seat`` ``gate``'s own request states, when that request is about this head; else ``""``."""
    request = read_request(requests_dir, pr_id, gate)
    if request is None or not on_head(request, head_sha):
        return ""
    return str(request.get("seat") or "").strip()


# ---------------------------------------------------------------------------
# Which seats a merge needs
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RequiredSeats:
    """The seats a merge of this head needs, where they came from, and why when there are none.

    ``fresh`` is a fresh resolution next to a recorded stack (only filled in when
    a recorded stack was found), so the merge record can say that the two differ.
    ``error`` is the refusal text when no seat list can be established at all.
    ``stack`` is the resolved stack before the class narrowed it, ``risk`` the
    class record (``RiskClass.to_record``) that did, and ``rule`` the rule the
    seats follow: :data:`RISK_SEAT_RULE` for a resolved stack judged by class,
    :data:`SEAT_RULE` for a named list or a merge judged under the older rule.
    """

    seats: Tuple[str, ...]
    source: str
    value: str = ""
    fresh: Optional[Tuple[str, ...]] = None
    note: str = ""
    error: str = ""
    stack: Tuple[str, ...] = ()
    risk: Optional[Dict[str, Any]] = None
    rule: str = SEAT_RULE
    #: The raw :data:`SEAT_RULE_KEY` value this decision was made under; empty
    #: when the key was unset (the default, and every merge before PR 4).
    rule_value: str = ""
    #: ``stack_source`` of the recorded request (``""`` for a record written before it existed
    #: and for any stack that is not a recorded one).
    stack_source: str = ""
    #: The gate profile (``gate_profile``, not the glob governance profile) the stack was decided
    #: under: from the recorded request for a recorded stack, from the fresh resolution otherwise.
    #: ``None`` is "unknown" (a named list, a record from before P6), never ``standard``. On a
    #: refused profile value ``profile`` stays ``None`` and ``profile_raw``/``profile_error`` say why (B13).
    profile: Optional[str] = None
    profile_source: Optional[str] = None
    profile_error: Optional[str] = None
    profile_raw: Optional[str] = None

    def risk_text(self) -> str:
        """The class, why, and the seats it requires; ``""`` when no class decided the seats."""
        if self.rule != RISK_SEAT_RULE:
            return ""
        risk = self.risk or {}
        cls = risk.get("risk_class") or "high"
        reason = risk.get("reason") or "geen risicoklasse vastgesteld (fail-closed)"
        return (
            f"risicoklasse {cls} ({reason}): vereiste seats {', '.join(self.seats) or 'geen'} "
            f"van stack {', '.join(self.stack) or 'geen'}"
        )


def seats_for_risk(stack: Sequence[str], risk: Any) -> Tuple[str, ...]:
    """The seats a review of a head of class ``risk`` requires from ``stack`` (D1: the one copy of the rule).

    The first seat of the stack, in stack order, at ``low`` and ``medium``;
    every seat at ``high`` and ``critical``. ``risk`` is a
    ``review_risk_class.RiskClass`` or a class name. Only a positive ``low`` or
    ``medium`` narrows: an unknown value, an empty one and ``None`` require
    every seat.
    """
    named = _seat_names(list(stack))
    value = getattr(risk, "risk_class", risk)
    known = value.strip().lower() if isinstance(value, str) else ""
    return named[:1] if known in _FIRST_SEAT_CLASSES else named


@dataclass(frozen=True)
class SeatSignalInput:
    """The one typed input of :func:`seats_for_signals` (plan, Invoercontract).

    ``stack`` is the project's review stack in order. Every other field is a
    row of the input contract and carries :data:`UNKNOWN` when its source could
    not be read; a missing count is ``None`` and a missing boolean ``None``,
    never zero or ``False``.

    ``seat1_takeover_from`` is ``""`` for a seat 1 filled by its own reviewer,
    the route or gate a takeover walked from when it was filled through another
    reviewer, and :data:`UNKNOWN` when that cannot be told. ``risk_paths`` are
    the ``(path, category)`` pairs the risk reading decided on; they are only
    trusted when ``risk_class`` is a known class. ``path_signal`` is ``""``
    when every deciding path can be classified and :data:`UNKNOWN` when one
    cannot (an unnormalisable path, a blank path or category): the signal such
    a path would fire cannot be told, so the rule keeps every seat. ``head_sha``
    is the exact 40-character head the outcome is bound to, and the sha the
    sample is drawn from; a sha that is not one is :data:`UNKNOWN`.
    The last three fields only decide :func:`takeover_full_fill` (OI-2701); they are no contract field.
    """

    stack: Tuple[str, ...] = ()
    seat1_outcome: str = UNKNOWN
    seat1_reviewer: str = UNKNOWN
    seat1_takeover_from: str = UNKNOWN
    real_warning_count: Optional[int] = None
    prescan_count: Optional[int] = None
    risk_class: str = UNKNOWN
    risk_paths: Tuple[Tuple[str, str], ...] = ()
    path_signal: str = ""
    irreversible: Optional[bool] = None
    head_sha: str = UNKNOWN
    seat1_reviewer_model: str = ""
    seat1_blocking_count: Optional[int] = None
    full_fill_pairs: Tuple[Tuple[str, str], ...] = ()
    #: True only when the risk reading's known ``caller`` class is above its known ``derived`` class (OI-2697).
    caller_escalated: bool = False

    def unknown_fields(self) -> Tuple[str, ...]:
        """The contract fields whose value is :data:`UNKNOWN`, by name, in contract order."""
        checks = (
            ("seat1_outcome", self.seat1_outcome in (_PASS, _FAIL)),
            ("seat1_reviewer", bool(self.seat1_reviewer) and self.seat1_reviewer != UNKNOWN),
            ("seat1_takeover_from", self.seat1_takeover_from != UNKNOWN),
            ("real_warning_count", _is_count(self.real_warning_count)),
            ("prescan_count", _is_count(self.prescan_count)),
            ("risk_class", _known_class(self.risk_class)),
            ("path_signal", self.path_signal != UNKNOWN),
            ("irreversible", isinstance(self.irreversible, bool)),
            ("head_sha", _full_sha(self.head_sha)),
        )
        return tuple(name for name, known in checks if not known)


@dataclass(frozen=True)
class SignalSeatDecision:
    """The output of :func:`seats_for_signals`: required seats, rule name, signals, unknown fields."""

    rule: str
    seats: Tuple[str, ...]
    signals: Tuple[str, ...]
    unknown: Tuple[str, ...]
    #: The ``gate:model`` approval that made a takeover count as seat 1 (OI-2701); ``""`` otherwise.
    takeover_full_fill: str = ""
    #: The signals that fired but the project switched off; they ask no seat and are not in ``signals``.
    switched_off: Tuple[str, ...] = ()

    def to_record(self) -> Dict[str, Any]:
        """The shape the door's ``shadow_seat_rule`` carries; ``takeover_full_fill`` only when one counted."""
        record: Dict[str, Any] = {
            "rule": self.rule, "seats": list(self.seats),
            "signals": list(self.signals), "unknown": list(self.unknown),
        }
        if self.takeover_full_fill:
            record["takeover_full_fill"] = self.takeover_full_fill
        return record


def seats_for_signals(
    signal_input: SeatSignalInput, switched_off: Sequence[str] = (),
) -> SignalSeatDecision:
    """The seats a review needs on this head under the signal rule (the one copy of that rule).

    Seat 1 only after a clean PASS of seat 1 on the exact head and no signal;
    every seat of the stack when a signal fired. Fail-closed: every seat when
    any contract field is :data:`UNKNOWN`, when seat 1 gave no outcome or a
    FAIL, when a takeover filled seat 1 and is no :func:`takeover_full_fill`, or
    when the risk class is unknown. A ``gate-merge`` path on its own is not a
    signal; a caller that deliberately asked for a class above the derived one
    is (``caller_escalation``, OI-2697). Pure: no I/O here — the caller reads the store and the key.

    A fired signal named in ``switched_off`` and in :data:`SWITCHABLE_SIGNALS` asks
    no seat and lands in the decision's ``switched_off``. No fail-closed case depends on it.
    """
    stack = _seat_names(list(signal_input.stack))
    fired = _fired_signals(signal_input)
    off = tuple(name for name in fired if name in SWITCHABLE_SIGNALS and name in switched_off)
    signals = tuple(name for name in fired if name not in off)
    unknown = signal_input.unknown_fields()
    full_fill = takeover_full_fill(signal_input)
    fail_closed = (
        bool(unknown)
        or signal_input.seat1_outcome != _PASS
        or (bool(signal_input.seat1_takeover_from) and not full_fill)
    )
    seats = stack if fail_closed or signals else stack[:1]
    return SignalSeatDecision(SIGNAL_SEAT_RULE, seats, signals, unknown, full_fill, off)


def takeover_full_fill(signal_input: SeatSignalInput) -> str:
    """The approving ``gate:model`` when a takeover fully fills seat 1, else ``""``: a known takeover whose
    reviewer and model are a pair in ``full_fill_pairs``, a PASS with a known zero blocking count, and both
    warning counts known. Only then is it judged like a direct seat-1 PASS, by its counts and every signal."""
    if signal_input.seat1_takeover_from in ("", UNKNOWN):
        return ""
    pair = (signal_input.seat1_reviewer, signal_input.seat1_reviewer_model)
    if not all(part and part != UNKNOWN for part in pair) or pair not in tuple(signal_input.full_fill_pairs):
        return ""
    blocking, counts = signal_input.seat1_blocking_count, (signal_input.real_warning_count, signal_input.prescan_count)
    clean = signal_input.seat1_outcome == _PASS and _is_count(blocking) and blocking == 0
    return f"{pair[0]}:{pair[1]}" if clean and all(map(_is_count, counts)) else ""


def signal_risk(risk: Any) -> Tuple[str, Tuple[Tuple[str, str], ...]]:
    """``(class, (path, category) pairs)`` from a recorded risk reading; ``UNKNOWN`` when it is unreadable.

    A reading whose own diff could not be read is ``UNKNOWN``, never a known
    ``high``: that is exactly ``high`` with a fail-closed reason and no deciding
    path.
    """
    if not isinstance(risk, dict):
        return UNKNOWN, ()
    deciding = risk.get("deciding")
    paths = tuple(
        (str(item.get("path") or ""), str(item.get("category") or ""))
        for item in (deciding if isinstance(deciding, list) else ())
        if isinstance(item, dict)
    )
    derived = str(risk.get("derived") or "").strip().lower()
    reason = str(risk.get("reason") or "")
    if derived not in _KNOWN_CLASSES:
        return UNKNOWN, paths
    if derived == "high" and not paths and reason.startswith("fail-closed:"):
        return UNKNOWN, paths
    cls = str(risk.get("risk_class") or "").strip().lower()
    return (cls if cls in _KNOWN_CLASSES else UNKNOWN), paths


def caller_escalated(risk: Any) -> bool:
    """Whether the risk reading's ``caller`` class is a known class above its known ``derived`` class.

    A missing, unknown or malformed ``caller`` or ``derived`` is ``False``: the
    unknown-class cases stay with the fail-closed rules of ``risk_class``.
    """
    if not isinstance(risk, dict):
        return False
    caller = str(risk.get("caller") or "").strip().lower()
    derived = str(risk.get("derived") or "").strip().lower()
    if caller not in _CLASS_RANK or derived not in _CLASS_RANK:
        return False
    return _CLASS_RANK[caller] > _CLASS_RANK[derived]


def _rounds_lines(rounds: Any) -> Tuple[Any, ...]:
    return tuple(getattr(rounds, "lines", ()) or ()) if rounds is not None else ()


def _accepted_seat_line(
    fills: Sequence[Any], seat: str, head: str, rounds: Any,
) -> Any:
    """The ledger line of the record the door accepted for ``seat``; ``None`` when there is none.

    Matched the way :func:`counted_fill` matches it: exact head, seat, the
    reviewer's gate, a PASS and the record's own report.
    """
    if not seat or rounds is None:
        return None
    fill = next((item for item in fills if item.seat == seat), None)
    if fill is None or not fill.filled or not isinstance(fill.record, dict):
        return None
    gate = str(fill.record.get("gate") or fill.reviewer or "")
    report = Path(str(fill.record.get("report_path") or "")).name
    matches = [
        line for line in _rounds_lines(rounds)
        if line.head_sha == head and line.seat == seat and line.reviewer == gate
        and line.verdict == "pass" and line.report_name == report
    ]
    return matches[-1] if matches else None


def signal_input_for(
    required: RequiredSeats, fills: Sequence[Any], rounds: Any, head_sha: str,
) -> SeatSignalInput:
    """The typed input of :func:`seats_for_signals` from one seat evaluation.

    The first seat of the stack supplies outcome, reviewer, warning counts and
    route; the risk reading supplies class, paths and ``irreversible``. Every
    field the store cannot answer stays :data:`UNKNOWN`. A deciding path the
    classifier could not read makes the path signal :data:`UNKNOWN`: whether it
    fires a security or schema signal cannot be told, so the rule keeps every
    seat instead of reading "no signal". The full-fill key is read only for a takeover (OI-2701).
    """
    stack = tuple(required.stack)
    seat = stack[0] if stack else ""
    accepted = _accepted_seat_line(fills, seat, head_sha, rounds)
    verdicts = {line.verdict for line in _rounds_lines(rounds) if seat and line.head_sha == head_sha and line.seat == seat}
    risk = required.risk if isinstance(required.risk, dict) else {}
    risk_class, risk_paths = signal_risk(risk)
    path_signal = "" if all(_path_classifiable(path, kind) for path, kind in risk_paths) else UNKNOWN
    takeover = UNKNOWN
    if accepted is not None:
        fill = next((item for item in fills if item.seat == seat), None)
        route = fill.route if fill is not None else ""
        takeover = accepted.takeover_from or ("" if route == ROUTE_DIRECT else (route or UNKNOWN))
    pairs = approved_full_fill_pairs() if takeover not in ("", UNKNOWN) else ()
    return SeatSignalInput(
        stack=stack,
        seat1_outcome=next(iter(verdicts)) if len(verdicts) == 1 else UNKNOWN,
        seat1_reviewer=(accepted.reviewer or UNKNOWN) if accepted is not None else UNKNOWN,
        seat1_takeover_from=takeover,
        real_warning_count=accepted.warning_count if accepted is not None else None,
        prescan_count=accepted.prescan_notice_count if accepted is not None else None,
        risk_class=risk_class,
        risk_paths=risk_paths,
        path_signal=path_signal,
        irreversible=risk.get("irreversible") if isinstance(risk.get("irreversible"), bool) else None,
        head_sha=head_sha or UNKNOWN,
        seat1_reviewer_model=accepted.reviewer_model if accepted is not None else "",
        seat1_blocking_count=accepted.blocking_count if accepted is not None else None,
        full_fill_pairs=pairs,
        caller_escalated=caller_escalated(risk),
    )


def _signal_decision(required: RequiredSeats, fills: Sequence[Any], rounds: Any, head_sha: str) -> SignalSeatDecision:
    """:func:`seats_for_signals` on one seat evaluation, with the project's switched-off signals."""
    return seats_for_signals(signal_input_for(required, fills, rounds, head_sha), switched_off_signals())


def _path_classifiable(path: Any, category: Any) -> bool:
    """Whether one deciding path can be classified: a blank path or category, or an
    unnormalisable path, cannot, and no signal can be read from such a pair."""
    from review_risk_class import CATEGORY_UNNORMALISABLE, path_is_unnormalisable

    kind = str(category or "").strip().lower()
    return bool(kind) and kind != CATEGORY_UNNORMALISABLE and not path_is_unnormalisable(path)


def _fired_signals(signal_input: SeatSignalInput) -> Tuple[str, ...]:
    """The signals that fired from the fields that are known, in :data:`SIGNAL_NAMES` order."""
    fired: List[str] = []
    if _is_count(signal_input.real_warning_count) and signal_input.real_warning_count > 0:
        fired.append("real_warning")
    if _known_class(signal_input.risk_class):
        # Only pairs that can be classified may fire a path signal; an
        # unclassifiable one is reported through ``path_signal`` instead.
        paths = [(path, kind) for path, kind in signal_input.risk_paths if _path_classifiable(path, kind)]
        if any(_is_security_path(path, category) for path, category in paths):
            fired.append("security_path")
        if any(_is_category(category, "schema") for _path, category in paths):
            fired.append("schema")
    if signal_input.irreversible is True:
        fired.append("irreversible")
    if _sample_fires(signal_input.head_sha):
        fired.append("sample")
    if signal_input.caller_escalated is True:
        fired.append("caller_escalation")
    return tuple(fired)


def _is_security_path(path: Any, category: Any) -> bool:
    """A security path by the risk category, the project's own list or ``smart_router.security_path_kind``."""
    from review_risk_class import CATEGORY_PROJECT_HIGH_RISK

    if _is_category(category, "security") or _is_category(category, CATEGORY_PROJECT_HIGH_RISK):
        return True
    text = str(path or "").strip()
    if not text:
        return False
    import smart_router

    return smart_router.security_path_kind(text) is not None


def _is_category(category: Any, wanted: str) -> bool:
    return str(category or "").strip().lower() == wanted


def _sample_fires(head_sha: Any) -> bool:
    """``int(sha256(head_sha), 16) % 5 == 0`` on the full 40-character head sha; ``False`` when it is not one."""
    sha = str(head_sha or "").strip().lower()
    if not _full_sha(sha):
        return False
    return int(hashlib.sha256(sha.encode("ascii")).hexdigest(), 16) % _SAMPLE_MODULUS == 0


def _full_sha(value: Any) -> bool:
    text = str(value or "").strip()
    return bool(_SHA40.fullmatch(text))


def _known_class(value: Any) -> bool:
    return isinstance(value, str) and value.strip().lower() in _KNOWN_CLASSES


def _is_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _seat_names(raw: Any) -> Tuple[str, ...]:
    if not isinstance(raw, (list, tuple)):
        return ()
    names: List[str] = []
    for item in raw:
        name = str(item or "").strip()
        if name and name not in names:
            names.append(name)
    return tuple(names)


def _pr_request_files(requests_dir: Path, pr_id: str) -> List[Path]:
    if not pr_id or any(ch in _GLOB_UNSAFE_CHARS for ch in pr_id) or not requests_dir.is_dir():
        return []
    slug = pr_id.lower().replace("-", "")
    found = set(requests_dir.glob(f"pr-{pr_id}-*.json")) | set(requests_dir.glob(f"{slug}-*-contract.json"))
    return sorted(found)


def pr_requests_on_head(requests_dir: Path, pr_id: str, head_sha: Optional[str]) -> List[Dict[str, Any]]:
    """Every request record of ``pr_id`` on this head, in file order.

    One scope rule for every reader of a request record (the recorded seats,
    the recorded risk class): this PR, this head (:func:`on_head`), and no
    offline test run (``gate_status.is_test_run_record``, OI-2113: read with a
    narrower marker, ``test_run: "TRUE"`` narrowed two seats to one).
    """
    from gate_status import is_test_run_record

    found: List[Dict[str, Any]] = []
    for path in _pr_request_files(Path(requests_dir), pr_id):
        request = _load_json(path)
        if request is None or is_test_run_record(request) or not on_head(request, head_sha):
            continue
        if _pr_matches(request, pr_id):
            found.append(request)
    return found


def recorded_config_seats(requests_dir: Path, pr_id: str, head_sha: Optional[str]) -> Optional[Dict[str, Any]]:
    """The ``review_seats`` (source ``config``) a request on this head recorded; the latest wins.

    ``None`` when no request on this head recorded the project's stack, for
    instance when every request named its stack explicitly.
    """
    best: Optional[Dict[str, Any]] = None
    best_at = ""
    for request in pr_requests_on_head(requests_dir, pr_id, head_sha):
        record = request.get("review_seats")
        if not isinstance(record, dict):
            continue
        seats = _seat_names(record.get("seats"))
        if record.get("source") != SOURCE_RECORDED or not seats:
            continue
        requested_at = str(request.get("requested_at") or "")
        if best is None or requested_at > best_at:
            best, best_at = dict(record, seats=list(seats)), requested_at
    return best


def _fresh_resolution() -> Tuple[Any, Optional[Exception]]:
    """``(ReviewSeats, None)`` from a fresh ``resolve_review_seats()``, or ``(None, the refusal)``."""
    from dispatch_spec import ReviewGateConfigError
    from review_seats import resolve_review_seats

    try:
        return resolve_review_seats(), None
    except ReviewGateConfigError as exc:  # the shared base: a bad stack and a bad governance profile both refuse by name
        return None, exc


def fresh_config_seats() -> Tuple[Optional[Tuple[str, ...]], str, str]:
    """``(seats, value, refusal)`` from a fresh ``resolve_review_seats()`` for this process's project."""
    resolved, refusal = _fresh_resolution()
    if resolved is None:
        return None, "", str(refusal)
    return resolved.seats, resolved.value, ""


def _fresh_profile_fields(resolved: Any, refusal: Optional[Exception]) -> Dict[str, Any]:
    """The gate profile fields of a fresh resolution; a refused profile value never reads as ``standard`` (B13)."""
    from gate_profile import GateProfileConfigError

    if resolved is not None:
        return {"profile": resolved.profile, "profile_source": resolved.profile_source, "profile_error": resolved.profile_error}
    if isinstance(refusal, GateProfileConfigError):
        return {
            "profile": None, "profile_source": refusal.source, "profile_error": str(refusal),
            "profile_raw": refusal.raw if isinstance(refusal.raw, str) else repr(refusal.raw),
        }
    return {}  # a refusal about the stack, not the profile: the profile of this moment is not known


def _recorded_profile_fields(recorded: Dict[str, Any]) -> Dict[str, Any]:
    """The gate profile fields the recorded request carries; absent keys stay unknown (``None``)."""
    fields: Dict[str, Any] = {}
    for key in ("profile", "profile_source", "profile_error", "profile_raw"):
        value = recorded.get(key)
        if isinstance(value, str) and value:
            fields[key] = value
    return fields


def required_seats(
    requests_dir: Path,
    pr_id: str,
    head_sha: Optional[str],
    *,
    seats: Optional[Sequence[str]] = None,
    seats_source: str = SOURCE_EXPLICIT,
    risk: Any = None,
    by_risk: bool = True,
) -> RequiredSeats:
    """The seats a merge of this head needs (see the module docstring for the order).

    A resolved stack is narrowed by :func:`seats_for_risk` with ``risk`` (a
    ``RiskClass``; ``None`` keeps every seat) unless ``by_risk`` is False. A
    named list (``seats``) keeps every seat.
    """
    if seats is not None:
        named = _seat_names(list(seats))
        if not named:
            return RequiredSeats((), seats_source, error=f"de opgegeven seat-lijst ({seats_source}) is leeg")
        return RequiredSeats(named, seats_source, value=",".join(named), stack=named)
    recorded = recorded_config_seats(Path(requests_dir), pr_id, head_sha)
    fresh_rs, fresh_error = _fresh_resolution()
    fresh = fresh_rs.seats if fresh_rs is not None else None
    value = fresh_rs.value if fresh_rs is not None else ""
    refusal = "" if fresh_error is None else str(fresh_error)
    if recorded is None:
        fields = _fresh_profile_fields(fresh_rs, fresh_error)
        if fresh is None:
            return RequiredSeats((), SOURCE_FRESH, error=refusal, **fields)
        resolved = RequiredSeats(fresh, SOURCE_FRESH, value=value, stack=fresh, stack_source=fresh_rs.stack_source, **fields)
    else:
        kept = tuple(recorded["seats"])
        resolved = RequiredSeats(
            kept, SOURCE_RECORDED, value=str(recorded.get("value") or ""), fresh=fresh,
            note=_recorded_note(kept, fresh, refusal), stack=kept,
            stack_source=str(recorded.get("stack_source") or ""), **_recorded_profile_fields(recorded),
        )
    if not by_risk:
        return resolved
    return _narrow_by_risk(resolved, risk)


def _narrow_by_risk(resolved: RequiredSeats, risk: Any) -> RequiredSeats:
    """``resolved`` narrowed by the class of the head, or refused by the ``light`` floor."""
    record = risk.to_record() if hasattr(risk, "to_record") else None
    recorded = resolved.source == SOURCE_RECORDED
    refusal = light_floor_refusal(resolved.stack, risk, recorded=recorded) or _recorded_below_current(resolved, risk)
    if refusal:
        return replace(resolved, seats=(), risk=record, rule=RISK_SEAT_RULE, error=refusal)
    return replace(resolved, seats=seats_for_risk(resolved.stack, risk), risk=record, rule=RISK_SEAT_RULE)


def _signal_risk(risk: Any) -> bool:
    """Whether a head's risk is a safety-floor signal: anything but a known low/medium class, or a gate-merge-only head.

    Fail-closed: ``None``, an unknown class, an unreadable class and a ``critical`` head are
    signals. A head is exempt only when its class is ``high``, every deciding path is
    ``gate-merge`` and the spec does not say irreversible (ADR-008 amendment, 2026-10-30).
    """
    import smart_router

    value = getattr(risk, "risk_class", risk)
    known = value.strip().lower() if isinstance(value, str) else ""
    if known in _FIRST_SEAT_CLASSES:
        return False
    deciding = getattr(risk, "deciding", None) or ()
    gate_merge_only = (
        known == "high" and bool(deciding) and getattr(risk, "irreversible", None) is False
        and all(category == smart_router.PLAN_SCOPE_GATE_MERGE for _path, category in deciding)
    )
    return not gate_merge_only


def light_floor_refusal(stack: Sequence[str], risk: Any, *, recorded: bool = False) -> str:
    """The refusal text when profile ``light`` governs a one-seat stack on a signal path, else ``""``.

    The safety floor under every profile (ADR-008 amendment, gate-profiel P0/P5): a security,
    schema, irreversible, outside-repo or store-resolution head keeps two seats. ``light`` on
    such a head is refused and says so; it is never quietly raised to two seats. The signal
    set is the risk class's own (``review_risk_class``, from ``smart_router``), not a second
    list. An explicit or operator-set stack with two seats does not refuse: the stack wins.
    On a ``recorded`` stack the text drops "set the profile to standard": that switch only
    moves the refusal to :func:`_recorded_below_current`.
    """
    if len(_seat_names(list(stack))) >= 2 or not _signal_risk(risk):
        return ""
    from gate_profile import GateProfileConfigError
    from review_seats import light_profile_governs_stack

    try:
        light = light_profile_governs_stack()
    except GateProfileConfigError as exc:
        return str(exc)
    if light is None:
        return ""
    why = getattr(risk, "reason", "") or "no risk class was established (fail-closed)"
    fix = "Name a two-seat stack in the request." if recorded else "Name a two-seat stack in the request, or set the profile to standard."
    return (
        f"gate profile light (source: {light.source}) refuses this head: {why}. A security, schema, "
        f"irreversible, outside-repo or store-resolution head keeps two review seats under every profile (ADR-008 floor). {fix}"
    )


def _recorded_below_current(resolved: RequiredSeats, risk: Any) -> str:
    """The refusal text when a recorded one-seat stack is below a two-seat current configuration on a signal head, else ``""``.

    Only a recorded stack whose record says ``stack_source == "profile"`` is not trusted: an
    operator's one-seat stack is not refused fresh, so recorded it is not refused either, and a
    record without the key wins (plan acceptance (b)). A fresh resolution that itself refused
    (``None``) is left to :func:`light_floor_refusal`, as in round 1.
    """
    fresh = resolved.fresh
    if resolved.source != SOURCE_RECORDED or fresh is None or len(fresh) < 2:
        return ""
    if resolved.stack_source != "profile":
        return ""
    if len(_seat_names(list(resolved.stack))) >= 2 or not _signal_risk(risk):
        return ""
    why = getattr(risk, "reason", "") or "no risk class was established (fail-closed)"
    return (
        f"the recorded stack ({', '.join(resolved.stack)}) is below the current configuration "
        f"({', '.join(fresh)}) on this head and its record says stack_source=profile, so it is not trusted: {why}. A new review request on this head records the current stack."
    )


def _recorded_note(kept: Tuple[str, ...], fresh: Optional[Tuple[str, ...]], refusal: str) -> str:
    if fresh is None:
        return (
            f"de geboekte stack ({', '.join(kept)}) geldt; een verse resolutie van "
            f"{REVIEW_STACK_KEY} weigert nu: {refusal}"
        )
    if fresh != kept:
        return (
            f"de geboekte stack ({', '.join(kept)}) geldt boven een verse resolutie "
            f"({', '.join(fresh)}): de review is aangevraagd tegen de geboekte stack (plan, acceptatie (b))"
        )
    return ""


# ---------------------------------------------------------------------------
# The reviewers on the head, each with its one seat
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SeatScope:
    """The head the evaluation is about, in the closure verifier's own scope terms.

    ``base_branch`` is the branch the PR merges into, as the PR names it. It
    scopes no record (it is not in :attr:`kwargs`); it is the base the risk
    class is read against (:func:`head_risk`).
    """

    pr_id: str
    results_dir: Path
    branch: Optional[str] = None
    project_id: Optional[str] = None
    head_sha: Optional[str] = None
    base_branch: Optional[str] = None

    @property
    def kwargs(self) -> Dict[str, Optional[str]]:
        return {"branch": self.branch, "project_id": self.project_id, "head_sha": self.head_sha}


@dataclass(frozen=True)
class SeatedRecord:
    """One review peer's record on the head and the seat it answers for (``""``: undeterminable)."""

    gate: str
    seat: str
    how: str
    record: Dict[str, Any]


def reviewer_gates(seats: Sequence[str]) -> Tuple[str, ...]:
    """The gates whose records the evaluation reads: every review peer, plus every required seat.

    A seat named explicitly (``seats=``) is read through its own record even
    when it is no review peer, so an explicit seat list means what it says.
    """
    from review_seats import review_peer_gates

    return tuple(sorted(set(review_peer_gates()) | set(seats)))


def stated_seats_on_head(scope: SeatScope, gates: Sequence[str]) -> Dict[str, str]:
    """Reviewer gate -> the seat its own request on this head states."""
    requests_dir = requests_dir_for(scope.results_dir)
    stated: Dict[str, str] = {}
    for gate in gates:
        seat = stated_seat(requests_dir, scope.pr_id, gate, scope.head_sha)
        if seat:
            stated[gate] = seat
    return stated


def _seated(gate: str, record: Dict[str, Any], stated: str) -> SeatedRecord:
    if stated:
        return SeatedRecord(gate, stated, HOW_STATED, record)
    origin = takeover_origin(record.get("takeover_path"))
    if origin:
        return SeatedRecord(gate, origin, HOW_TAKEOVER, record)
    if record.get("takeover") is True:
        # Claims a takeover and does not say of which seat: it answers for none.
        return SeatedRecord(gate, "", HOW_UNKNOWN, record)
    return SeatedRecord(gate, gate, HOW_OWN, record)


def records_on_head(
    scope: SeatScope, stated: Dict[str, str], gates: Sequence[str],
) -> Dict[str, Tuple[SeatedRecord, ...]]:
    """Every reviewer's in-scope records on the head, keyed by gate, each with its one seat.

    Read through ``closure_verifier._find_gate_results``, in the order the merge
    door has always read them (the contract record first). The first record of
    a gate is the one that may fill a seat (:func:`seated_records`); every one of
    them can reject the head (:func:`blocking_records`, OI-2113). One reader for
    both, so the scope rules (this PR, this head, no test run) cannot drift
    between the record that fills a seat and the records that reject.
    """
    import closure_verifier as cv

    found: Dict[str, Tuple[SeatedRecord, ...]] = {}
    for gate in gates:
        records = cv._find_gate_results(gate, scope.pr_id, scope.results_dir, **scope.kwargs)
        if records:
            found[gate] = tuple(_seated(gate, record, stated.get(gate, "")) for record in records)
    return found


def seated_records(on_head: Dict[str, Tuple[SeatedRecord, ...]]) -> Dict[str, SeatedRecord]:
    """Per gate, the record that may fill a seat: its first in-scope record.

    That is the record ``closure_verifier._find_gate_result`` returns for the
    gate: the slot the merge door has always judged.
    """
    return {gate: records[0] for gate, records in on_head.items()}


@dataclass(frozen=True)
class Rejection:
    """One review peer on the head that rejected it, the seat it answered for, and how it said so.

    ``contradicted`` is True when the record's JSON did not say FAIL and its
    report on disk did (a FAIL verdict or a blocking finding): invariant 7 of
    the merge door, read for every reviewer and not only for one that fills a seat.
    """

    gate: str
    seat: str
    status: str
    contradicted: bool = False

    def text(self) -> str:
        if self.contradicted:
            return (
                f"{self.gate} (reviewer voor seat {self.seat or 'onbekend'}) zegt {self.status!r} in zijn "
                "JSON, maar zijn rapport op schijf draagt een FAIL-verdict of een blokkerende bevinding: "
                "het rapport spreekt de JSON tegen, en een afkeuring blokkeert de merge, ook naast een "
                "pass op een andere seat"
            )
        where = f" (reviewer voor seat {self.seat})" if self.seat and self.seat != self.gate else ""
        return (
            f"{self.gate}{where} keurde deze kop af ({self.status!r}, blokkerende bevinding): een afkeuring "
            "blokkeert de merge, ook naast een pass op een andere seat"
        )


def report_rejects(record: Dict[str, Any]) -> bool:
    """Does the report on disk of a record that reviewed carry a FAIL verdict or a blocking finding?

    Read with the merge door's own reader (``closure_verifier._report_blocking_indicators``),
    whatever the record's JSON says. Only a record that reviewed is read (status
    pass, fail or partial review): an outage or a gate that never ran has no
    review to contradict. A record without a report on disk, or with one that
    cannot be read, is incomplete, never a rejection: it fills no seat and does
    not block on its own.

    A reviewer run the writer reclassified (``unavailable`` with reason
    ``verdict_without_findings``, ADR-080) did review, so its report is read
    too, and it rejects unless all four conditions of
    ``closure_verifier.report_reclassification_holds`` hold; without a readable
    report it rejects, because nothing proves the absence.
    """
    import closure_verifier as cv
    from gate_status import FAIL_STATES, PARTIAL_REVIEW_STATES, PASS_STATES, canonical_status

    reclassified = cv.is_reclassified_without_findings(record)
    if not reclassified and canonical_status(record) not in PASS_STATES | FAIL_STATES | PARTIAL_REVIEW_STATES:
        return False
    report_path = record.get("report_path")
    if not isinstance(report_path, str) or not report_path.strip():
        # A reclassification nobody can check against its report is no proof of absence.
        return reclassified
    indicators = cv._report_blocking_indicators(Path(report_path.strip()), record)
    return reclassified if indicators is None else bool(indicators)


def blocking_records(on_head: Dict[str, Tuple[SeatedRecord, ...]]) -> Tuple[Rejection, ...]:
    """Every review peer on the head that rejected it, in its JSON or in its report: blocking always blocks.

    Every in-scope record of a peer is read, not only the one that fills a
    seat (OI-2113): an outage in ``<n>-<gate>-contract.json`` hid a FAIL in
    ``pr-<n>-<gate>.json`` beside it, and the door said GO. A peer is named
    once, by the first of its records that rejects.
    """
    from review_seats import review_peer_gates

    peers = review_peer_gates()
    found: List[Rejection] = []
    for gate, records in sorted(on_head.items()):
        if gate not in peers:
            continue
        rejection = next((hit for hit in map(_rejection, records) if hit is not None), None)
        if rejection is not None:
            found.append(rejection)
    return tuple(found)


def _rejection(entry: SeatedRecord) -> Optional[Rejection]:
    """How one record rejects the head (its JSON, or its report against its JSON), or ``None``."""
    from gate_status import canonical_status, decided_verdict

    status = canonical_status(entry.record)
    if decided_verdict(entry.record) == "fail":
        return Rejection(entry.gate, entry.seat, status)
    if report_rejects(entry.record):
        return Rejection(entry.gate, entry.seat, status, contradicted=True)
    return None


def rejections_on_head(
    pr_id: str,
    results_dir: Path,
    *,
    branch: Optional[str] = None,
    project_id: Optional[str] = None,
    head_sha: Optional[str] = None,
) -> Tuple[Rejection, ...]:
    """The rejection scan :func:`evaluate_review_seats` runs, for an evaluator that judges one seat.

    The governance enforcer's ``<gate>_required`` checks judge one seat, not
    the head. They ask this so they never credit a seat on a head the merge
    door refuses because a review peer rejected it (OI-2113). Same reader,
    same scope arguments, same peers as the door.
    """
    scope = SeatScope(str(pr_id), Path(results_dir), branch, project_id, head_sha)
    gates = reviewer_gates(())
    return blocking_records(records_on_head(scope, stated_seats_on_head(scope, gates), gates))


# ---------------------------------------------------------------------------
# Filling the seats
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SeatFill:
    """One required seat: filled or not, by whom, through which route, and the route's own words.

    ``spoke`` says whether a reviewer answering for this seat rendered a
    decided verdict on the head. A seat that is unfilled and has not spoken is
    waiting (``action_required``); one that spoke and is still unfilled was
    judged and did not hold (``failure``).

    ``record`` is the seat's evidence. For a filled seat it is the exact record
    the route accepted, so track closure checks the contract hash and the
    report of that record (``closure_verifier._seat_rule_checks``), and
    ``vnx-gate/review`` and ``vnx pr-ready`` read it too. For an unfilled seat
    it is the record that answered for the seat and did not hold; ``None`` when
    no record answered for the seat at all.
    """

    seat: str
    filled: bool
    reviewer: str
    route: str
    message: str
    spoke: bool
    could_fill: Tuple[str, ...] = ()
    evidence_via: str = ""
    record: Optional[Dict[str, Any]] = field(default=None, compare=False, repr=False)


def _excluded(seat: str, seats: Sequence[str], seated: Dict[str, SeatedRecord], taken: Dict[str, str]) -> frozenset:
    """Reviewers that may not sign for ``seat``: one that fills, or answers for, another required seat."""
    counted = {reviewer for other, reviewer in taken.items() if other != seat}
    answering = {gate for gate, entry in seated.items() if entry.seat in seats and entry.seat != seat}
    return frozenset(counted | answering)


def _own_for_seat(seat: str, seated: Dict[str, SeatedRecord]) -> Optional[Dict[str, Any]]:
    entry = seated.get(seat)
    return entry.record if entry is not None and entry.seat == seat else None


def _reviewer_of(seat: str, verdict: Dict[str, Any]) -> str:
    return str(verdict.get("evidence_gate") or seat)


def _claimed_round(scope: SeatScope, seats: Sequence[str], seated, stated) -> Dict[str, Tuple[str, Dict[str, Any]]]:
    """Phase 1: the seat's own record and the successors that answer for it."""
    import closure_verifier as cv

    settled: Dict[str, Tuple[str, Dict[str, Any]]] = {}
    for seat in seats:
        verdict = cv._seat_claimed_verdict(
            seat, scope.pr_id, scope.results_dir, own=_own_for_seat(seat, seated),
            stated_seats=stated, **scope.kwargs,
        )
        if verdict is not None:
            route = ROUTE_TAKEOVER if verdict.get("evidence_gate") else ROUTE_DIRECT
            settled[seat] = (route, verdict)
    return settled


def _booking_round(scope, seats, seated, settled) -> None:
    """Phase 2: the OI-1719 obligation booking, for a reviewer no other seat counts."""
    import closure_verifier as cv

    for seat in seats:
        if seat in settled:
            continue
        exclude = _excluded(seat, seats, seated, _taken(settled))
        verdict = cv._consult_obligation_takeover_booking(
            seat, scope.pr_id, scope.results_dir, exclude=exclude, **scope.kwargs,
        )
        if verdict is not None:
            settled[seat] = (ROUTE_BOOKING, verdict)


def _absence_round(scope, seats, seated, settled) -> None:
    """Phase 3: a partial review, a confirmed absence (independent peer), or nothing at all."""
    import closure_verifier as cv

    for seat in seats:
        if seat in settled:
            continue
        own = seated.get(seat)
        if own is not None and own.how == HOW_UNKNOWN:
            settled[seat] = (ROUTE_PEER, {
                "verdict": "NO-GO", "gate": seat,
                "message": (
                    f"{seat} claimt een overname maar draagt een lege of afwezige takeover_path: "
                    "voor welke seat het record spreekt is niet vast te stellen, dus het vult er geen"
                ),
            })
            continue
        verdict = cv._seat_absence_verdict(
            seat, scope.pr_id, scope.results_dir,
            own_record=own.record if own is not None and own.seat == seat else None,
            read_other_seat=own.seat if own is not None and own.seat != seat else "",
            exclude=_excluded(seat, seats, seated, _taken(settled)), **scope.kwargs,
        )
        settled[seat] = (ROUTE_PEER, verdict)


def _taken(settled: Dict[str, Tuple[str, Dict[str, Any]]]) -> Dict[str, str]:
    return {
        seat: _reviewer_of(seat, verdict)
        for seat, (_route, verdict) in settled.items()
        if verdict.get("verdict") == "GO"
    }


def _disqualify(seats: Sequence[str], settled) -> None:
    from provider_switch import REASON_LANE_UNSANDBOXED, UNSANDBOXED_SEAT_GATES  # ADR-100 decision 5

    for seat in seats:
        route, verdict = settled[seat]
        if verdict.get("verdict") == "GO" and _reviewer_of(seat, verdict) in UNSANDBOXED_SEAT_GATES:
            settled[seat] = (route, {"verdict": "NO-GO", "gate": seat, "message": f"{REASON_LANE_UNSANDBOXED}: never fills seat {seat}"})


def _distinct(seats: Sequence[str], settled) -> None:
    """A reviewer that the routes counted for two seats fills only the first of them."""
    holder: Dict[str, str] = {}
    for seat in seats:
        route, verdict = settled[seat]
        if verdict.get("verdict") != "GO":
            continue
        reviewer = _reviewer_of(seat, verdict)
        if reviewer in holder:
            settled[seat] = (route, {
                "verdict": "NO-GO", "gate": seat,
                "message": (
                    f"{reviewer} vult al seat {holder[reviewer]}: een reviewer vult één seat, "
                    f"dus seat {seat} heeft geen eigen reviewer"
                ),
            })
            continue
        holder[reviewer] = seat


def _spoke(seat: str, seated: Dict[str, SeatedRecord], filled: bool) -> bool:
    from gate_status import decided_verdict

    if filled:
        return True
    return any(entry.seat == seat and decided_verdict(entry.record) for entry in seated.values())


def _answering_record(
    seat: str, verdict: Dict[str, Any], seated: Dict[str, SeatedRecord],
) -> Optional[Dict[str, Any]]:
    """The seat's evidence (see :class:`SeatFill`).

    A filled seat: the record its route accepted, carried beside the GO
    (``evidence_record``, ``closure_verifier._accepted``), never a second lookup
    of the reviewer's slot. That slot can hold another record than the one a
    booking pointed at. An unfilled seat: of the records that answer for it, one
    that rendered a verdict first, the seat gate's own first.
    """
    from gate_status import decided_verdict

    if verdict.get("verdict") == "GO":
        return verdict["evidence_record"]
    answering = sorted(
        (entry for entry in seated.values() if entry.seat == seat),
        key=lambda entry: (not decided_verdict(entry.record), entry.gate != seat, entry.gate),
    )
    return answering[0].record if answering else None


def fill_seats(scope: SeatScope, seats: Sequence[str], seated, stated) -> Tuple[SeatFill, ...]:
    """Fill every seat through the evidence routes, in three rounds, one reviewer per seat."""
    settled = _claimed_round(scope, seats, seated, stated)
    _booking_round(scope, seats, seated, settled)
    _absence_round(scope, seats, seated, settled)
    _disqualify(seats, settled)
    _distinct(seats, settled)
    taken = _taken(settled)
    fills: List[SeatFill] = []
    for seat in seats:
        route, verdict = settled[seat]
        filled = verdict.get("verdict") == "GO"
        reviewer = _reviewer_of(seat, verdict) if filled else ""
        fills.append(SeatFill(
            seat=seat, filled=filled, reviewer=reviewer,
            route=route if filled else "", message=str(verdict.get("message") or ""),
            spoke=_spoke(seat, seated, filled), evidence_via=str(verdict.get("evidence_via") or ""),
            could_fill=() if filled else could_fill(seat, _excluded(seat, seats, seated, taken)),
            record=_answering_record(seat, verdict, seated),
        ))
    return tuple(fills)


def _report_fallback(function: str, exc: Exception, fallback: str) -> None:
    """One stderr line for a failed read, before its fallback is used: a failure is never swallowed.

    The line names the function, the exception type and its message (folded
    onto the one line), and what the fallback means for the refusal text.
    """
    message = " ".join(str(exc).split())
    print(
        f"[review_seat_evaluation] {function}: {type(exc).__name__}: {message}. Terugval: {fallback}",
        file=sys.stderr,
    )


def _takeover_chain() -> List[str]:
    """The operator's takeover chain, in order (fresh, as the request side reads it).

    The chain only orders a hint in a refusal text; the refusal never depends
    on it. A failed read is reported on stderr and the chain is then empty.
    """
    try:
        import config_runtime

        raw = config_runtime.get(TAKEOVER_CHAIN_KEY) or ""
    except Exception as exc:
        _report_fallback("_takeover_chain", exc, (
            f"{TAKEOVER_CHAIN_KEY} niet gelezen; de weigering noemt per open seat alleen de seat "
            "zelf als mogelijke vuller, zonder opvolgers uit de overnameketen"
        ))
        raw = ""
    return [item.strip() for item in raw.split(",") if item.strip()]


def could_fill(seat: str, excluded: frozenset) -> Tuple[str, ...]:
    """The reviewers that could still fill ``seat``: the seat itself, then its chain successors,
    minus every reviewer another seat already counts."""
    chain = _takeover_chain()
    order = [seat] + (chain[chain.index(seat) + 1:] if seat in chain else [])
    return tuple(gate for gate in order if gate not in excluded)


# ---------------------------------------------------------------------------
# The round ledger (R1, track review-stopregel-en-lichte-stoelen)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RecordedMerge:
    """The ``mergen-met-OI`` verdict a merge record carries (RG-4 round 3, OI-2506).

    Read back from ``review_seats.round_ledger.merge_with_oi`` on the
    ``pr_merged`` receipt: the verdict the door counted when it merged, with the
    head it was given for. Closure fills the codex seat with it and lifts that
    seat's veto on that head only — the same judgement the door made, never a
    second one.
    """

    verdict_id: str
    head_sha: str
    cap_rule: str
    oi_ids: Tuple[str, ...] = ()


@dataclass(frozen=True)
class DoorRounds:
    """The round ledger as the door reads it for one PR (``review_rounds``).

    ``refusal`` is set when no PASS of this PR can be counted: the ledger is
    no regular file or is unreadable for it, or the PR is not opened in it (a
    PR reviewed before R1, or one whose verdicts were booked without a gate
    request, until ``vnx review rounds open --pr N --reason``), or a tiebreaker
    sent the capped PR back to plan (R2b, ``terug-naar-plan``). ``cap`` is the B3
    count over the codex seat, ``override`` the reason of the door's
    ``--override-b3``, ``override_carrier`` what carried it (``flag`` or
    ``env``, RG-5), and ``grant`` the extra round a tiebreaker's
    ``verkleinen`` granted past the cap (R2a); ``merge_with_oi`` the standing
    ``mergen-met-OI`` verdict that lets the codex seat count on this head
    without a PASS, with ``merge_refusal`` saying why a verdict that stands
    here does not count (R2c, RG-4). ``recorded`` (RG-4 round 3) says the
    ledger was read from a merge record, not from the live ledger: track
    closure judges the merge under the verdict it merged with, and the PASSes
    it merged past are not counted again (:func:`merge_record_rounds`).
    """

    path: str
    pr_number: int
    lines: Tuple[Any, ...] = ()
    refusal: str = ""
    cap: Any = None
    override: str = ""
    override_carrier: str = ""
    grant: Any = None
    merge_with_oi: Any = None
    merge_refusal: str = ""
    recorded: bool = False

    @property
    def capped(self) -> bool:
        return self.cap is not None and self.cap.capped

    def to_record(self) -> Dict[str, Any]:
        """What the merge record (``pr_merged``) carries about the ledger, the override and the OI verdict."""
        record: Dict[str, Any] = {"path": self.path, "lines": len(self.lines), "refusal": self.refusal}
        if self.cap is not None:
            record["cap"] = self.cap.to_record()
        if self.override:
            record["override"] = {
                "flag": "--override-b3", "carrier": self.override_carrier,
                "reason": self.override, "applied": self.capped,
            }
        if self.grant is not None:
            record["granted_round"] = {"verdict_id": self.grant.verdict_id, "dispatch_id": self.grant.dispatch_id}
        if self.merge_with_oi is not None:
            standing = self.merge_with_oi
            record["merge_with_oi"] = {
                "verdict_id": standing.verdict_id, "pr_number": standing.pr_number, "head_sha": standing.head_sha,
                "cap_rule": standing.cap_rule, "outcome": standing.outcome, "approved": True,
                "oi_ids": list(standing.oi_ids),
            }
        return record


def door_rounds(
    scope: SeatScope, b3_override: str = "", b3_override_carrier: str = "",
) -> Optional[DoorRounds]:
    """The round ledger for this PR, or ``None`` when the store keeps none.

    ``b3_override_carrier`` (RG-5) is what carried the override reason —
    ``flag`` for ``--override-b3``, ``env`` for the ``VNX_OVERRIDE_B3`` pair —
    and is recorded next to the reason in the merge record.

    A store without ``review_gates/rounds.ndjson`` predates R1: the gate creates
    the ledger the first time it runs in a store (``ReviewGateManager``), and
    from then on every PASS of every PR of that store must be in it. A ledger
    path that is not a regular file is not an absent ledger: it is refused
    (``review_rounds.ledger_state``). The door counts a PR only when the ledger
    holds its whole review history (its ``opened`` line), so a PR that only has
    lines booked after R1 is refused as well. A PR id that is no number has no
    line in a ledger keyed by PR number.
    """
    import review_rounds

    path = review_rounds.ledger_path_for_results(scope.results_dir)
    if path is None or not scope.pr_id.isdigit():
        return None
    pr_number = int(scope.pr_id)
    try:
        if review_rounds.ledger_state(path) == "absent":
            return None
        ledger = review_rounds.read_ledger(path)
    except review_rounds.RoundLedgerError as exc:
        return DoorRounds(str(path), pr_number, refusal=f"het rondegrootboek is onleesbaar: {exc}")
    unreadable = review_rounds.unreadable_text(ledger, pr_number)
    if unreadable:
        return DoorRounds(str(path), pr_number, refusal=f"het rondegrootboek telt deze PR niet: {unreadable}")
    project_id = review_rounds.store_project_id(path.parent)
    lines = ledger.for_pr(project_id, pr_number)
    if not ledger.is_opened(project_id, pr_number):
        return DoorRounds(str(path), pr_number, lines, refusal=(
            f"PR #{pr_number} is niet geopend in het rondegrootboek {path}, dus geen PASS van deze PR telt aan "
            f"de deur. Is er vóór R1 gereviewd, of is een uitspraak geboekt zonder gate-aanvraag, dan opent de "
            f"operator de PR met `{review_rounds.open_command(pr_number)}`; de cap begint bij die regel op nul"
        ))
    cap = review_rounds.cap_state(
        lines, pr_number, project_id=project_id, state_dir=review_rounds.ledger_state_dir(path),
    )
    since = ledger.since(project_id, pr_number)
    grant = _door_grant(path.parent.parent, cap, since) if cap.capped else None
    returned = _returned_to_plan(path.parent.parent, cap, since) if cap.capped else ""
    merge_with_oi, merge_refusal = None, ""
    if cap.capped and not returned:
        # A store the door could not read is already a refusal above: it names no verdict here either.
        merge_with_oi, merge_refusal = _door_merge_with_oi(path.parent.parent, cap, scope.head_sha or "", since)
    return DoorRounds(
        str(path), pr_number, lines, refusal=returned, cap=cap, override=b3_override.strip(),
        override_carrier=b3_override_carrier, grant=grant, merge_with_oi=merge_with_oi,
        merge_refusal=merge_refusal,
    )


def merge_record_rounds(scope: SeatScope, recorded: Any) -> Optional[DoorRounds]:
    """The round ledger as a merge record carries it, for track closure (RG-4 round 3, OI-2506).

    ``recorded`` is the ``merge_with_oi`` block of the record's
    ``review_seats.round_ledger``, read as the door wrote it. ``None`` — a
    merge without a verdict, or a record from before RG-4 — keeps closure
    judging exactly as it did: no fill, no veto lift.

    A block that cannot be read, does not say the operator approved it, or
    names another head than the one the merge record carries, fills and lifts
    nothing and puts the reason in ``merge_refusal``. The head is the binding:
    a verdict counts on the head it names and on no other, at the door and at
    closure alike.
    """
    if recorded is None:
        return None
    pr_number = int(scope.pr_id) if scope.pr_id.isdigit() else 0

    def refusal(message: str) -> DoorRounds:
        return DoorRounds("", pr_number, recorded=True, merge_refusal=message)

    if not isinstance(recorded, dict):
        return refusal(
            f"het merge-record draagt een mergen-met-OI-blok dat geen object is ({recorded!r}): "
            "het oordeel telt hier niet")
    verdict_id = str(recorded.get("verdict_id") or "").strip()
    head = str(recorded.get("head_sha") or "").strip()
    cap_rule = str(recorded.get("cap_rule") or "").strip()
    oi_ids = recorded.get("oi_ids")
    if not verdict_id or not head or not isinstance(oi_ids, list) or not all(isinstance(i, str) for i in oi_ids):
        return refusal(
            f"het mergen-met-OI-blok op het merge-record is onvolledig (verdict_id {verdict_id or 'geen'}, "
            f"kop {head[:12] or 'geen'}, oi_ids {oi_ids!r}): het oordeel telt hier niet")
    if recorded.get("approved") is not True:
        return refusal(
            f"het merge-record draagt {verdict_id} zonder akkoord van de operator (approved is niet true): "
            "het oordeel telt hier niet")
    record_head = scope.head_sha or ""
    if head != record_head:
        return refusal(
            f"het merge-record draagt het mergen-met-OI-oordeel {verdict_id} op kop {head[:12]}, maar deze "
            f"merge ging over kop {record_head[:12] or 'onbekend'}: een oordeel telt alleen op de kop die het noemt")
    return DoorRounds("", pr_number, recorded=True, merge_with_oi=RecordedMerge(verdict_id, head, cap_rule, tuple(oi_ids)))


def _door_grant(state_dir: Path, cap: Any, since: str) -> Any:
    import review_cap_verdicts

    return review_cap_verdicts.door_grant(state_dir, cap, since=since)


def _door_merge_with_oi(state_dir: Path, cap: Any, head_sha: str, since: str) -> Tuple[Any, str]:
    """The standing ``mergen-met-OI`` verdict for ``head_sha`` and why it does not count (R2c, RG-4).

    A store that cannot be read is a refusal for the codex seat, never a counted
    verdict: whether one stands and was approved cannot be told.
    """
    import review_cap_verdicts

    try:
        standing = review_cap_verdicts.standing_merge(state_dir, cap, head_sha, since=since)
    except review_cap_verdicts.CapVerdictError as exc:
        return None, (
            f"PR #{cap.pr_number} staat op de B3-cap en de uitspraken van de tiebreaker zijn onleesbaar ({exc}): "
            f"of een mergen-met-OI-oordeel op kop {head_sha[:12]} telt, is niet vast te stellen")
    return standing.verdict, standing.refusal


def _returned_to_plan(state_dir: Path, cap: Any, since: str) -> str:
    """Why no PASS of a capped PR counts because the tiebreaker sent it back to plan (R2b); ``""`` when it did not.

    A ``terug-naar-plan`` verdict that stands closes the PR at the door: no
    seat counts, on no head, and ``--override-b3`` does not lift it (it lifts
    the cap, not a verdict). A verdict store that cannot be read refuses too:
    whether the PR went back cannot be told.
    """
    import review_cap_verdicts
    import review_rounds

    try:
        verdict = review_cap_verdicts.door_return(state_dir, cap, since=since)
    except review_cap_verdicts.CapVerdictError as exc:
        return (
            f"PR #{cap.pr_number} staat op de B3-cap en de uitspraken van de tiebreaker zijn onleesbaar ({exc}): "
            f"of de PR terug naar plan ging is niet vast te stellen, dus geen PASS telt"
        )
    if verdict is None:
        return ""
    return (
        f"PR #{cap.pr_number} is door de tiebreaker terug naar plan gestuurd ({verdict.verdict_id}, "
        f"{verdict.cap_rule} -> terug-naar-plan op kop {verdict.head_sha[:12]}): geen PASS van welke seat ook "
        f"telt nog, op geen enkele kop, ook niet met {review_rounds.OVERRIDE_FLAG}. De deliverable gaat opnieuw "
        f"door de promotie; het werk komt in een nieuwe PR"
    )


def _uncounted(fill: SeatFill, message: str) -> SeatFill:
    """A seat whose PASS the round ledger does not count: judged, and it did not hold."""
    from dataclasses import replace

    return replace(fill, filled=False, reviewer="", route="", message=message, spoke=True, could_fill=(), evidence_via="")


def _filled_by_merge(fill: SeatFill, rounds: DoorRounds) -> SeatFill:
    """The codex seat as a standing ``mergen-met-OI`` verdict counts it: filled, on that head only.

    The verdict, its approval and its complete aftermath were read for this head
    by ``review_cap_verdicts.standing_merge``; the remaining blockers are open
    items, so no PASS exists to point at. The record that answered for the seat
    stays its evidence (it is the counted round); the route names what fills it.
    """
    verdict = rounds.merge_with_oi
    reviewer = str((fill.record or {}).get("gate") or fill.seat)
    return replace(fill, filled=True, reviewer=reviewer, route=ROUTE_MERGE_WITH_OI, spoke=True, could_fill=(),
                   evidence_via=ROUTE_MERGE_WITH_OI, message=(
                       f"seat {fill.seat}: het mergen-met-OI-oordeel {verdict.verdict_id} ({verdict.cap_rule}) op "
                       f"kop {verdict.head_sha[:12]} is goedgekeurd en zijn nasleep staat geboekt: "
                       f"{len(verdict.oi_ids)} resterende blocker(s) zijn open items, dus de codex-seat telt hier "
                       f"zonder PASS"))


def _cap_refusal(fill: SeatFill, rounds: DoorRounds, head_sha: str) -> str:
    """Why the codex seat of a PR at the B3 cap is not filled; ``""`` when the cap does not hold it.

    A standing ``mergen-met-OI`` verdict on this head fills the seat instead
    (``_filled_by_merge``); a verdict that stands but does not count is its own
    refusal, in its own words (R2c, RG-4).
    """
    import review_rounds

    if fill.seat != review_rounds.CODEX_SEAT or not rounds.capped or rounds.override:
        return ""
    if rounds.merge_with_oi is not None:
        return ""
    if review_rounds.round_granted_past_cap(rounds.cap, head_sha=head_sha, grant=rounds.grant, lines=rounds.lines):
        return ""
    if rounds.merge_refusal:
        return rounds.merge_refusal
    return (
        f"PR #{rounds.pr_number} staat op de B3-cap ({rounds.cap.summary()}): een PASS in de codex-seat "
        f"telt dan alleen als hij de extra ronde van een tiebreaker-uitspraak is "
        f"(`{review_rounds.CAP_VERDICT_COMMAND.format(pr=rounds.pr_number)}`); doorgaan kan anders alleen met "
        f'{review_rounds.OVERRIDE_USAGE}, dat met zijn reden in het merge-record komt'
    )


def counted_fill(fill: SeatFill, rounds: DoorRounds, scope: SeatScope, stated: Dict[str, str]) -> SeatFill:
    """``fill`` as the round ledger counts it: a PASS fills its seat only when its line is in the ledger.

    The line must be for the head under review, in the seat the verdict was
    given in (the seat its request stated, else the takeover origin, else its
    gate), by that reviewer, with that report, and a PASS. A PASS put in
    ``results/`` outside the gate has no line and fills nothing.

    The codex seat of a PR at the cap is filled by a standing
    ``mergen-met-OI`` verdict instead of a PASS (:func:`_filled_by_merge`), on
    that head only (R2c, RG-4). A ledger read from a merge record
    (``rounds.recorded``) counts no PASS again: the door counted them when it
    merged, and closure judges the merge under that count.
    """
    import review_rounds

    if rounds.refusal:
        return _uncounted(fill, rounds.refusal) if fill.filled else fill
    if fill.seat == review_rounds.CODEX_SEAT and rounds.merge_with_oi is not None:
        return _filled_by_merge(fill, rounds)
    if not fill.filled:
        # A verdict that stands but does not count (no per-use approval, aftermath not
        # complete) speaks for itself; the generic "seat unfilled" does not.
        if fill.seat == review_rounds.CODEX_SEAT and rounds.merge_refusal and not rounds.override:
            return replace(fill, message=rounds.merge_refusal)
        return fill
    if rounds.recorded:
        return fill
    record = fill.record or {}
    head_sha = scope.head_sha or str(record.get("commit_sha") or "")
    cap_text = _cap_refusal(fill, rounds, head_sha)
    if cap_text:
        return _uncounted(fill, cap_text)
    gate = str(record.get("gate") or fill.reviewer)
    seat = seat_for(gate, stated=str(record.get("seat") or stated.get(gate, "")), takeover_path=record.get("takeover_path"))
    report = Path(str(record.get("report_path") or "")).name
    if any(
        line.head_sha == head_sha and line.seat == seat and line.reviewer == gate
        and line.verdict == "pass" and line.report_name == report
        for line in rounds.lines
    ):
        return fill
    return _uncounted(fill, (
        f"de PASS van {gate} (seat {seat}) op kop {head_sha[:12] or 'onbekend'} staat niet in het "
        f"rondegrootboek {rounds.path}: een uitspraak die niet geteld is, telt aan de deur niet als PASS"
    ))


# ---------------------------------------------------------------------------
# The evaluation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SeatEvaluation:
    """The seat answer for one PR head: required seats, their fills, and what blocks.

    ``rounds`` is the round ledger the fills were counted against (R1), or
    ``None`` when none was read (a store without one, or track closure, which
    judges a merge under the rule it was merged under).
    """

    scope: SeatScope
    required: RequiredSeats
    fills: Tuple[SeatFill, ...]
    blocking: Tuple[Rejection, ...]
    hints: Dict[str, str]
    rounds: Optional[DoorRounds] = None
    #: The signal decision this evaluation was narrowed by, under
    #: :data:`SIGNAL_SEAT_RULE`; ``None`` for every other rule.
    signal: Optional[SignalSeatDecision] = None

    @property
    def seats(self) -> Tuple[str, ...]:
        return self.required.seats

    @property
    def unfilled(self) -> Tuple[SeatFill, ...]:
        return tuple(fill for fill in self.fills if not fill.filled)

    @property
    def go(self) -> bool:
        return bool(self.seats) and not self.required.error and not self.blocking and not self.unfilled

    def fill_for(self, seat: str) -> Optional[SeatFill]:
        return next((fill for fill in self.fills if fill.seat == seat), None)

    def message(self) -> str:
        if self.required.error:
            return f"de vereiste review-seats zijn niet vast te stellen: {self.required.error}"
        parts = [rejection.text() for rejection in self.blocking]
        parts += [_unfilled_text(fill, self.hints.get(fill.seat, "")) for fill in self.unfilled]
        if not parts:
            parts = [_filled_text(self)]
        if self.required.risk_text():
            parts.insert(0, self.required.risk_text())
        if self.required.rule == SIGNAL_SEAT_RULE and self.signal is not None:
            signals = ", ".join(self.signal.signals) or "geen"
            unknown = ", ".join(self.signal.unknown)
            text = f"signaalregel: signalen {signals}" + (f"; onbekend: {unknown}" if unknown else "")
            if self.signal.switched_off:
                text += f"; switched off: {', '.join(self.signal.switched_off)} ({SIGNALS_OFF_KEY})"
            if self.signal.takeover_full_fill:
                text += f"; overname telt als stoel 1: {self.signal.takeover_full_fill} ({TAKEOVER_FULL_FILL_KEY})"
            parts.insert(0, text)
        if self.required.note:
            parts.append(self.required.note)
        if self.rounds is not None and self.rounds.override and self.rounds.capped:
            parts.append(f"OVERRIDE B3: de cap ({self.rounds.cap.rule}) is overruled, reden: {self.rounds.override}")
        if self.rounds is not None and self.rounds.merge_with_oi is not None:
            standing = self.rounds.merge_with_oi
            parts.append(
                f"MERGEN-MET-OI: {standing.verdict_id} telt op kop {standing.head_sha[:12]} met het akkoord van de "
                f"operator en een geboekte nasleep; alleen de codex-seat wordt hierdoor geheven")
        return "; ".join(parts)

    def _profile_trail(self) -> Dict[str, Any]:
        """The gate profile the seats were decided under (gate-profiel P6, B8/B13/B14).

        Not ``profile_stack`` (the glob governance profile's stack) and not the governance
        profile: this is ``VNX_GOVERNANCE_PROFILE``. ``None`` is "unknown", never ``standard``.
        ``profile_raw`` is written only for a refused value. ``required_error`` is the text of
        ``RequiredSeats.error`` (a ``light`` refusal on a signal path, an unreadable stack).
        """
        required = self.required
        trail: Dict[str, Any] = {
            "profile": required.profile,
            "profile_source": required.profile_source,
            "profile_error": required.profile_error,
            "stack_source": required.stack_source or None,
            "required_error": required.error or None,
        }
        if required.profile_raw is not None:
            trail["profile_raw"] = required.profile_raw
        return trail

    def to_record(self) -> Dict[str, Any]:
        """The shape the merge record carries (``review_seats`` on the ``pr_merged`` receipt)."""
        record = {
            "rule": self.required.rule,
            "pr_id": self.scope.pr_id,
            "head_sha": self.scope.head_sha or "",
            "seats": list(self.seats),
            "source": self.required.source,
            "value": self.required.value,
            "fresh_seats": list(self.required.fresh) if self.required.fresh is not None else None,
            "note": self.required.note,
            "filled_by": {fill.seat: fill.reviewer for fill in self.fills if fill.filled},
            "routes": {fill.seat: fill.route for fill in self.fills if fill.filled},
            "unfilled": [fill.seat for fill in self.unfilled],
            "blocking": [rejection.gate for rejection in self.blocking],
            "verdict": "GO" if self.go else "NO-GO",
        }
        if self.required.rule_value:
            record["rule_value"] = self.required.rule_value
        record.update(self._profile_trail())
        if self.required.rule == RISK_SEAT_RULE:
            risk = self.required.risk or {}
            record.update({
                "base_branch": self.scope.base_branch,
                "stack": list(self.required.stack),
                "required_seats": list(self.seats),
                "risk_class": risk.get("risk_class") or "high",
                "risk_reason": risk.get("reason") or "geen risicoklasse vastgesteld (fail-closed)",
                "risk_source": risk.get("source") or "",
                "risk": risk or None,
            })
        if self.required.rule == SIGNAL_SEAT_RULE:
            decision = self.signal
            risk = self.required.risk or {}
            record.update({
                "base_branch": self.scope.base_branch,
                "stack": list(self.required.stack),
                "required_seats": list(self.seats),
                "signals": list(decision.signals) if decision is not None else [],
                "unknown": list(decision.unknown) if decision is not None else [],
                "risk_class": risk.get("risk_class") or "high",
            })
            if decision is not None and decision.takeover_full_fill:
                record["takeover_full_fill"] = decision.takeover_full_fill
            if decision is not None and decision.switched_off:
                record["signals_switched_off"] = list(decision.switched_off)
        if self.rounds is not None:
            record["round_ledger"] = self.rounds.to_record()
        return record


def _unfilled_text(fill: SeatFill, hint: str) -> str:
    text = f"seat {fill.seat}: {fill.message}"
    if hint:
        text += f" — {hint}"
    if fill.could_fill:
        text += f" — kan nog gevuld worden door: {', '.join(fill.could_fill)}"
    return text


def _filled_text(evaluation: SeatEvaluation) -> str:
    if len(evaluation.fills) == 1:
        return evaluation.fills[0].message
    filled = ", ".join(
        f"{fill.seat}={fill.reviewer}" + ("" if fill.route == ROUTE_DIRECT else f" ({fill.route})")
        for fill in evaluation.fills
    )
    return (
        f"elke seat van de review-stack ({evaluation.required.source}: {', '.join(evaluation.seats)}) "
        f"is gevuld door een eigen reviewer op deze kop: {filled}"
    )


def _family_of(gate: str) -> str:
    """The provider family the refusal's ``vnx providers on <family>`` names.

    A failed lookup is reported on stderr; the gate's bare name stands in.
    """
    try:
        import provider_switch

        return provider_switch.family_of(gate)
    except Exception as exc:
        family = gate[:-5] if gate.endswith("_gate") else gate
        _report_fallback("_family_of", exc, (
            f"de weigering noemt `vnx providers on {family}`, afgeleid uit de kale poortnaam {gate}"
        ))
        return family


def _switch_text(seat: str, gate: str, detail: str) -> str:
    family = _family_of(gate)
    return (
        f"{gate} staat uit via de provider-schakelaar ({detail or 'provider_switched_off'}) en telt "
        f"nooit als pass. Twee uitwegen: `vnx providers on {family}`, of een project-override van "
        f"{REVIEW_STACK_KEY} die seat {seat} niet noemt"
    )


def _chain_exhausted(scope: SeatScope, seat: str) -> Optional[Dict[str, Any]]:
    path = Path(scope.results_dir) / f"pr-{scope.pr_id}-{seat}-chain-exhausted.json"
    return _load_json(path) if path.is_file() else None


def _unfilled_hint(scope: SeatScope, seat: str, seated: Dict[str, SeatedRecord]) -> str:
    """The chain and switch facts a refusal for an unfilled seat names."""
    from provider_switch import REASON_LANE_UNSANDBOXED, REASON_SWITCHED_OFF

    refusal_reasons = (REASON_SWITCHED_OFF, REASON_LANE_UNSANDBOXED)

    import no_reader_left

    exhausted = None if _spoke(seat, seated, False) else _chain_exhausted(scope, seat)
    left = no_reader_left.text(exhausted, seat, scope.pr_id, scope.head_sha or "") if exhausted else ""
    parts: List[str] = [left]
    if not left:  # no record, or one about another head: that one counts for nothing
        exhausted = None
    switched = []
    own = seated.get(seat)
    if own is not None and own.record.get("reason") in refusal_reasons:
        switched.append((seat, str(own.record.get("reason_detail") or "")))
    for hop in (exhausted or {}).get("takeover_path") or []:
        if isinstance(hop, dict) and hop.get("reason") in refusal_reasons and hop.get("gate"):
            switched.append((str(hop["gate"]), str(hop.get("detail") or "")))
    seen = set()
    for gate, detail in switched:
        if gate not in seen:
            seen.add(gate)
            parts.append(_switch_text(seat, gate, detail))
    if not _spoke(seat, seated, False):
        import obligation_after_gate

        parts.append(obligation_after_gate.seat_hint(scope, seat, seated))
    return "; ".join(part for part in parts if part)


def head_risk(scope: SeatScope, checkout: Optional[Path] = None) -> Any:
    """The ``RiskClass`` of the head under evaluation, read the way the door reads it (D2).

    ``review_risk_class.merge_head_risk_class``: fetch the PR head and the PR's
    base branch (``scope.base_branch``), read the diff in ``checkout`` and check
    it against the records of the head. ``checkout`` ``None`` is the checkout
    the store belongs to; a store whose checkout cannot be established, and a
    scope without a base, have no readable diff, so their class is ``high``.
    """
    import review_risk_class

    return review_risk_class.merge_head_risk_class(
        requests_dir_for(scope.results_dir), scope.pr_id, scope.head_sha or "",
        base_branch=scope.base_branch, branch=scope.branch, checkout=checkout, results_dir=scope.results_dir,
    )


def evaluate_review_seats(
    pr_id: str,
    results_dir: Path,
    *,
    branch: Optional[str] = None,
    project_id: Optional[str] = None,
    head_sha: Optional[str] = None,
    seats: Optional[Sequence[str]] = None,
    seats_source: str = SOURCE_EXPLICIT,
    b3_override: str = "",
    b3_override_carrier: str = "",
    round_ledger: bool = True,
    merge_with_oi: Any = None,
    checkout: Optional[Path] = None,
    by_risk: bool = True,
    base_branch: Optional[str] = None,
    rule: str = RISK_SEAT_RULE,
    rule_value: str = "",
) -> SeatEvaluation:
    """The seat answer for ``pr_id`` on ``head_sha``: the one function every evaluator calls.

    ``seats`` names the required seats directly (track closure passes the merge
    record's list, ``seats_source`` says where it came from); ``None`` resolves
    them as the module docstring describes. ``branch``/``project_id``/``head_sha``
    are the closure verifier's scope arguments, with the same three-way meaning.

    A resolved stack is narrowed by the risk class of ``head_sha``
    (:func:`head_risk`), read in ``checkout`` (``None``: the checkout the store
    belongs to) against ``base_branch``, the PR's own base (``baseRefName``).
    ``None`` there is a base nobody read, and the class is ``high``.
    ``by_risk=False`` keeps every seat of the stack: track closure of a merge
    recorded under :data:`SEAT_RULE`.

    Every fill is then counted against the round ledger (R1, :func:`counted_fill`)
    when the store keeps one: a PASS fills its seat only when its line is there,
    and the codex seat of a PR at the B3 cap is not filled unless ``b3_override``
    (the door's ``--override-b3`` reason) says why. ``b3_override_carrier``
    (``flag`` or ``env``, RG-5) is recorded with it. ``round_ledger=False`` skips
    that count: track closure judges a merged PR under the rule it merged under.

    ``rule`` (track ``tweede-stoel-op-signaal``, PR 4) is the rule the door
    reads through :func:`active_seat_rule`; :data:`SIGNAL_SEAT_RULE` narrows a
    resolved stack with :func:`seats_for_signals` and records the rule, the
    signals and every ``UNKNOWN`` field. An explicit ``seats`` list is judged
    as named, and any other value keeps the risk rule. ``rule_value`` is the raw
    key value, recorded so an unknown one is named rather than read as "off".

    ``merge_with_oi`` (RG-4 round 3, OI-2506) is the ``merge_with_oi`` block of
    the merge record closure is judging. With ``round_ledger=False`` it is read
    through :func:`merge_record_rounds`: the codex seat is filled and its veto
    lifted exactly as the door did on that head, and a block that names another
    head (or cannot be read) refuses instead. ``None`` — every other caller,
    and every merge record without the block — changes nothing.
    """
    scope = SeatScope(str(pr_id), Path(results_dir), branch, project_id, head_sha, base_branch)
    signal_rule = rule == SIGNAL_SEAT_RULE and seats is None
    by_risk = by_risk and seats is None
    required = required_seats(
        requests_dir_for(scope.results_dir), scope.pr_id, head_sha, seats=seats, seats_source=seats_source,
        risk=head_risk(scope, checkout) if (by_risk or signal_rule) else None, by_risk=by_risk,
    )
    if rule_value:
        required = replace(required, rule_value=rule_value)
    # Under the signal rule every seat of the stack must be read before the
    # rule can narrow; the decision then keeps the fills of the seats it names.
    fill_seats_for = required.stack if signal_rule else required.seats
    gates = reviewer_gates(fill_seats_for)
    stated = stated_seats_on_head(scope, gates)
    on_head = records_on_head(scope, stated, gates)
    seated = seated_records(on_head)
    fills = fill_seats(scope, fill_seats_for, seated, stated) if fill_seats_for else ()
    import review_rounds

    rounds = (
        door_rounds(scope, b3_override, b3_override_carrier) if round_ledger
        else merge_record_rounds(scope, merge_with_oi)
    )
    blocking = blocking_records(on_head)
    if rounds is not None and rounds.merge_with_oi is not None:
        # The verdict lifts the codex seat's veto on this head only (revision 1b
        # point 4): the second seat's rejection and every other one stay vetoes.
        blocking = tuple(rejection for rejection in blocking if rejection.seat != review_rounds.CODEX_SEAT)
    if rounds is not None:
        fills = tuple(counted_fill(fill, rounds, scope, stated) for fill in fills)
    decision: Optional[SignalSeatDecision] = None
    if signal_rule:
        if required.stack:
            decision = _signal_decision(required, fills, rounds, scope.head_sha or UNKNOWN)
            required = replace(required, seats=decision.seats, rule=SIGNAL_SEAT_RULE)
            fills = tuple(fill for fill in fills if fill.seat in decision.seats)
        else:
            required = replace(required, rule=SIGNAL_SEAT_RULE)
    hints = {fill.seat: _unfilled_hint(scope, fill.seat, seated) for fill in fills if not fill.filled}
    return SeatEvaluation(scope, required, fills, blocking, hints, rounds, decision)
