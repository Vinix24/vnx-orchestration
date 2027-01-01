"""``vnx inbox ask`` / ``answer``, the ``ref`` grammar and the reader for sources 1, 2 and 8 (ADR-076 decisions 3 to 8).

A point closes only on the state its ``ref`` names, read-only; an unreadable source gives an ``unknown`` line (ADR-063).
"""
from __future__ import annotations
import contextlib
import hashlib
import importlib
import io
import json
import re
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    import operator_queue as oq
    import operator_queue_steering_verdict as steering
    import tracks as tracks_lib
    from forge_project_target import project_checkout_path
    from project_root import resolve_central_data_dir
    from daily_metrics.proposal_ledger import LedgerUnreadable, ledger_path, read_events
except ImportError:  # vnx-silent-except: imported as scripts.lib.operator_queue_ask
    from scripts.lib import operator_queue as oq
    from scripts.lib import operator_queue_steering_verdict as steering
    from scripts.lib import tracks as tracks_lib
    from scripts.lib.forge_project_target import project_checkout_path
    from scripts.lib.project_root import resolve_central_data_dir
    from scripts.lib.daily_metrics.proposal_ledger import LedgerUnreadable, ledger_path, read_events

BRON = {"promote": 1, "besluit": 2, "vraag": 8}
FORMS = ("dlv:<id>", "oi:<id>", "track:<id>:<fase>", "config:<sleutel>", "verdict:<id>", "antwoord:<hash>", "pr:<n>", "proposal:<id>",
         "rulegap:<role>:<class>:<mechanism>", "msg:<message_id>:<reason>", "grant:<proposal_sha256>", "action:<proposal_id>",
         "revision:<proposal_id>")
_ID = r"[A-Za-z0-9][A-Za-z0-9._-]*"
_REF = {
    "dlv": re.compile(rf"^dlv:({_ID})$"), "oi": re.compile(rf"^oi:({_ID})$"),
    "track": re.compile(rf"^track:({_ID}):([a-z]+)$"), "config": re.compile(r"^config:([A-Za-z0-9_.-]+)$"),
    "verdict": re.compile(rf"^verdict:({_ID})$"), "antwoord": re.compile(r"^antwoord:([0-9a-f]{12})$"),
    "pr": re.compile(r"^pr:([1-9][0-9]{0,8})$"),
    "proposal": re.compile(r"^proposal:([0-9a-f]{12})\Z"),
    "rulegap": re.compile(r"^rulegap:([A-Za-z0-9][A-Za-z0-9_-]*):(KC|NSF|NSL|EI|TP|RACE|OTHER):([a-z][a-z0-9_]*)\Z"),
    "msg": re.compile(r"^msg:(M-[0-9a-f]{16}):(no_ack|unknown|stale)\Z"),
    "grant": re.compile(r"^grant:([0-9a-f]{64})\Z"), "action": re.compile(r"^action:(A-[0-9a-f]{16})\Z"),
    "revision": re.compile(r"^revision:(A-[0-9a-f]{16})\Z"),
}
RULEGAP_ACCEPT, RULEGAP_REJECT = "accept", "reject"  # ADR-107: the whole answer vocabulary of a rulegap point
# The one list of what ``answer`` takes: per kind the quote the morning agenda prints (None: the proposal's copy block).
ANSWER_QUOTES = {"antwoord": "...", "pr": "...", "proposal": "later", "rulegap": RULEGAP_ACCEPT, "grant": None}
# What the agenda says with a point: how a refused kind closes, or what else a printed quote could have been.
REF_NOTES = {
    "dlv": "closes once its dispatch leaves proposed or its track is done",
    "oi": "closes once the open item is closed, done, deferred or wontfix",
    "track": "closes once the track reaches the phase in the ref, or is done",
    "config": "closes once that project config key is changed",
    "verdict": "closes once the cap verdict point for the same ref is decided",
    "msg": "closes once the message leaves the waiting state",
    "action": "closes once the proposal no longer waits in the approval box; end it by hand with a command of its copy block",
    "revision": "closes once a new version is offered, or once you stop the wait with the command of its copy block",
    "proposal": 'later only defers, "afgewezen" rejects; approve in your own terminal: vnx daily-metrics approve <id> --action "..."',
    "rulegap": f"the command records {RULEGAP_ACCEPT}; the other answer is {RULEGAP_REJECT}",
}
OI_ANSWERED = frozenset({"closed", "done", "deferred", "wontfix"})
MAX_QUOTE = 300

class RefRefused(ValueError):
    """The ref is not one of the forms of ADR-076, its amendments, ADR-115, ADR-116 and ADR-118, or its point may not open."""

def parse_ref(text: Any) -> Tuple[str, Tuple[str, ...]]:
    """``(kind, parts)`` of a ref; raises RefRefused naming the forms for anything else."""
    if isinstance(text, str):
        for kind, pattern in _REF.items():
            found = pattern.match(text)
            if found:
                if kind == "track" and found.group(2) not in tracks_lib.VALID_PHASES:
                    break
                return kind, found.groups()
    raise RefRefused("ref is not one of: " + ", ".join(FORMS))

def answer_kind(ref: str) -> Optional[str]:
    """The kind of a ref that ``answer`` takes, else None; a ``grant:`` ref counts only in its exact form."""
    kind, colon, _ = ref.partition(":")
    if not colon or kind not in ANSWER_QUOTES or (kind == "grant" and not _REF["grant"].match(ref)):
        return None
    return kind

def normalise_question(vraag: str) -> str:
    """Lower case, whitespace collapsed to one space, nothing else (ADR-076 decision 3)."""
    return " ".join(vraag.lower().split())

def question_ref(vraag: str) -> str:
    return "antwoord:" + hashlib.sha256(normalise_question(vraag).encode("utf-8")).hexdigest()[:12]

def ask(project_id: str, *, bron: str, ref: str, vraag: str, sluit_bij: str, kopieerblok: str = "",
        opened_by: str, now: Optional[str] = None, state_dir: Optional[Path] = None,
        ceiling: Optional[int] = None, reason: Optional[str] = None,
        data_root: Optional[Path] = None, question_class: Optional[str] = None,
        advice: Optional[str] = None, about: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Open a point of source promote (1), besluit (2) or vraag (8); None when it already exists.
    A ``pr:<n>`` point needs ``ceiling`` and ``reason`` (ADR-088 decision 6, see ``_ask_pr``).
    A ``dlv:<id>`` ref on a dispatch past ``proposed`` is refused (``_dlv_refusal``); ``data_root`` locates its state db.
    A ``grant:<proposal_sha256>`` ref opens only with the texts of a proposal in the grants ledger (``_grant_refusal``).
    ``question_class`` and ``advice`` are recorded only, and are no part of the point id; a blank advice is none.
    ``about`` is the proposal the question is about (ADR-123 decision 10, see ``_about_refusal``).
    Raises RefRefused (bad ref or bron/ref mismatch) or operator_queue.QueueRefused (secret, bad field)."""
    if bron not in BRON:
        raise RefRefused("bron is one of: " + ", ".join(BRON))
    if bron == "vraag" and ref == "antwoord":
        ref = question_ref(vraag)
    kind, parts = parse_ref(ref)
    if kind in ("action", "revision"):  # the copy block goes into a terminal, so nobody else gives the text
        raise RefRefused(f"the approval box opens each {kind}:<proposal_id> point itself")
    if kind == "dlv":
        _dlv_refusal(project_id, parts[0], data_root)
    if bron == "promote" and kind != "dlv":
        raise RefRefused("bron promote takes only a dlv:<id> ref")
    if kind in ("proposal", "rulegap", "msg", "grant") and bron != "besluit":
        raise RefRefused(f"a {kind}:... ref opens only with bron besluit")
    extra: Dict[str, Any] = {} if question_class is None else {"question_class": question_class}
    if advice is not None and advice.strip():
        extra["advice"] = advice
    if about is not None:
        _about_refusal(project_id, about, state_dir)
        extra["about"] = about
    if kind == "pr":
        if bron != "besluit":
            raise RefRefused("a pr:<n> ref opens only with bron besluit")
        return _ask_pr(project_id, ref=ref, vraag=vraag, sluit_bij=sluit_bij, kopieerblok=kopieerblok,
                       opened_by=opened_by, now=now, state_dir=state_dir, ceiling=ceiling, reason=reason,
                       extra=extra)
    if ceiling is not None or reason is not None:
        raise RefRefused("--ceiling and --reason are only for a pr:<n> ref")
    if kind == "grant":
        _grant_refusal(project_id, parts[0], vraag, kopieerblok, state_dir)
    return oq.open_point(project_id, bron=BRON[bron], ref=ref, vraag=vraag, sluit_bij=sluit_bij,
                         kopieerblok=kopieerblok, opened_by=opened_by, now=now, state_dir=state_dir,
                         extra=extra)

def _about_refusal(project_id: str, proposal_id: str, state_dir: Optional[Path]) -> None:
    """Only a proposal in the approval ledger of this project's box is taken; each failure has its own words."""
    if not oq.PROPOSAL_ID.fullmatch(proposal_id):
        raise RefRefused("--action is not a proposal id (A- and 16 hex characters)")
    try:
        box = importlib.import_module("action_list")  # lazy: it imports operator_queue
        ledger = (Path(state_dir) if state_dir is not None else oq.state_dir_for(project_id)) / box._LEDGER
        ledger.lstat()
        held = box.w.read(ledger, project_id)
    except FileNotFoundError:
        raise RefRefused("--action: this project has no approval ledger; no point opened") from None
    except Exception as exc:  # its text can hold a path, so only the code or the type goes on
        raise RefRefused(f"--action: the approval ledger cannot be read ({getattr(exc, 'code', type(exc).__name__)}); "
                         "no point opened") from None
    if held.code:
        raise RefRefused(f"--action: the approval ledger cannot be read ({held.code}); no point opened")
    if proposal_id not in held.proposals:
        raise RefRefused("--action: the approval ledger does not know this proposal; no point opened")

def _grant_proposal(project_id: str, sha: str, state_dir: Optional[Path]) -> Tuple[str, str, str]:
    """``(expires_at, question, copy block)`` of a proposal in the grants ledger beside this inbox (ADR-116).
    RefRefused for a ledger that is unreadable or does not know it; the text holds a code, never a path or a role."""
    try:
        sg = importlib.import_module("standing_grants")  # lazy: it imports operator_queue
        where = Path(state_dir) if state_dir is not None else oq.state_dir_for(project_id)
        proposal = sg.read_fold(where, project_id).proposals.get(sha)
        if proposal is not None:
            return proposal.expires_at, sg.question(proposal), sg.copy_block(sha)
    except Exception as exc:  # its text can hold a path, so only the code or the type goes on
        raise RefRefused(f"the grants ledger gives no proposal ({getattr(exc, 'code', type(exc).__name__)})") from None
    raise RefRefused("the grants ledger does not know this proposal")

def _grant_refusal(project_id: str, sha: str, vraag: Any, kopieerblok: Any, state_dir: Optional[Path]) -> None:
    """The id of a ``grant:`` point is fixed, so a point with another text would block the real one for good."""
    if (vraag, kopieerblok) != _grant_proposal(project_id, sha, state_dir)[1:]:
        raise RefRefused("the question and the copy block are not the ones of this proposal; no point opened")

def _dlv_refusal(project_id: str, dispatch_id: str, data_root: Optional[Path]) -> None:
    """Refuse a ``dlv:`` ref whose dispatch the reader (``_eval_dlv``) would close at once: state is not ``proposed``.
    A missing row opens (the reader says ``unknown``, never closes); an unreadable state db is refused (fail closed)."""
    root = Path(data_root) if data_root is not None else resolve_central_data_dir(project_id)
    src = _Source(project_id, root / "state")
    try:
        row = src.dispatch(dispatch_id)
    except (OSError, sqlite3.Error) as exc:
        raise RefRefused(f"dlv:{dispatch_id}: dispatch state is unreadable ({type(exc).__name__}: {exc}); no point opened") from exc
    finally:
        src.close()
    if row is None:
        return
    state = row["state"]
    if not isinstance(state, str) or not state.strip():
        raise RefRefused(f"dlv:{dispatch_id}: dispatches.state is empty; no point opened")
    if state != "proposed":
        raise RefRefused(f"dlv:{dispatch_id} is already in state {state}, so the point would close at the next read; "
                         "ask a question ref instead (bron vraag, ref antwoord) for a decision on work past proposed")

def _pr_points(state: Dict[str, Any], ref: str) -> List[Dict[str, Any]]:
    return sorted((p for p in state["points"].values() if p["bron"] == BRON["besluit"] and p["ref"] == ref),
                  key=lambda p: p["revisie"])

def _ask_pr(project_id: str, *, ref: str, ceiling: Any, reason: Any, now: Optional[str],
            state_dir: Optional[Path], extra: Dict[str, Any], **fields: Any) -> Optional[Dict[str, Any]]:
    """Revision +1 for a ceiling above the latest (or none), lapsing older open ones; the same or lower is refused."""
    if not oq._int(ceiling, 1) or reason not in oq.GRANT_REASONS:
        raise oq.QueueRefused("ask: a pr:<n> ref needs --ceiling (an integer above 0) and --reason, one of: "
                              + ", ".join(sorted(oq.GRANT_REASONS)))
    state = oq.read_state(project_id, state_dir=state_dir)
    if state["status"] != "ok":
        raise oq.QueueUnreadable(state["reason"], state["line"])
    mine = _pr_points(state, ref)
    if mine and mine[-1]["ceiling"] is not None and ceiling <= mine[-1]["ceiling"]:  # an older point has none
        raise oq.QueueRefused(f"ask: ceiling {ceiling} is not above ceiling {mine[-1]['ceiling']} of revision "
                              f"{mine[-1]['revisie']} for {ref}; no new point")
    revision = mine[-1]["revisie"] + 1 if mine else 1
    line = oq.open_point(project_id, bron=BRON["besluit"], ref=ref, revisie=revision, now=now, state_dir=state_dir,
                         extra={**extra, "ceiling": ceiling, "reason": reason}, **fields)
    for older in (p for p in mine if p["state"] == "open"):
        oq.close_point(project_id, older["point_id"], uitkomst="vervallen", bewijs=f"replaced by revision {revision}",
                       now=now, state_dir=state_dir)
    return line

def _rulegap_quote_refusal(ref: str, quote: Any) -> Optional[str]:
    """ADR-107: a rulegap point is answered with exactly ``accept`` or ``reject``; anything else is refused."""
    if ref.startswith("rulegap:") and quote not in (RULEGAP_ACCEPT, RULEGAP_REJECT):
        return f"a rulegap: point is answered with exactly {RULEGAP_ACCEPT} or {RULEGAP_REJECT}"
    return None

def _answer_refusal(points: Dict[str, Any], lines: List[Dict[str, Any]], point_id: str, quote: Any,
                    grant: bool, stamp: str) -> Optional[str]:
    """Why ``answer`` (``--grant`` when ``grant``) is refused on this ledger, or None; run before and under the lock."""
    point = points.get(point_id) or {}
    ref = str(point.get("ref"))
    newer = [p["revisie"] for p in _pr_points({"points": points}, ref) if p["revisie"] > point["revisie"]] if ref.startswith("pr:") else []
    mine = [ln for ln in lines if ln.get("point_id") == point_id]
    for_grant = bool(_REF["grant"].match(ref))
    shown = [oq.parse_ts(ln["ts"]) for ln in mine if ln["kind"] == "presented" and ln["kanaal"] != "cli"]
    at = oq.parse_ts(stamp)  # of the answer line; `standing_grants.accept` wants the presentation strictly before it
    before = at is not None and any(one is not None and one < at for one in shown)
    for failed, why in ((not point, "the point does not exist"), (point.get("state") != "open", "the point is closed"),
                        (any(ln["kind"] == "answer" for ln in mine), "the point is already answered"),
                        (grant and not ref.startswith("pr:"), "--grant needs a pr:<n> point"),
                        (answer_kind(ref) is None, f"only a point with a {', '.join(k + ':' for k in ANSWER_QUOTES)} ref is answered here; the source decides the others"),
                        (bool(_rulegap_quote_refusal(ref, quote)), str(_rulegap_quote_refusal(ref, quote))),
                        (bool(newer), f"revision {max(newer or [0])} of {ref} replaces this point"),
                        (not isinstance(quote, str) or not quote.strip() or len(quote) > MAX_QUOTE, f"the quote is empty or over {MAX_QUOTE} characters"),
                        (for_grant and not shown, "a grant: point needs to be presented to the operator on a channel other than cli"),
                        (for_grant and not before, "a grant: point needs to be presented before the second of the answer; try again in a second"),
                        (grant and not shown, "--grant needs the point presented to the operator on a channel other than cli"),
                        (grant and (point.get("ceiling") is None or point.get("reason") is None),
                         "--grant needs a ceiling and a reason on the point")):
        if failed:
            return "answer: " + why
    return None

def answer(project_id: str, point_id: str, *, quote: str, vastgelegd_door: str, now: Optional[str] = None,
           state_dir: Optional[Path] = None, grant: bool = False, env: Optional[Dict[str, str]] = None,
           isatty: Optional[bool] = None) -> Dict[str, Any]:
    """Record Vincent's own words for an ``antwoord:``, ``pr:``, ``proposal:``, ``rulegap:`` or ``grant:``
    point: one ``answer`` line, nothing else (decision 6, ADR-088 decisions 5 and 6); ``grant`` puts the PR-size exception on it (``operator_queue_grant``).
    Refused (QueueRefused, nothing written) on an answered point or once a higher ``pr:`` revision exists.
    ``grant``, and any answer on a ``grant:`` point (ADR-116), needs actor class operator or t0 and a presentation."""
    lines = oq.read_lines(project_id, state_dir=state_dir)
    points = oq._fold(lines)
    if grant or _REF["grant"].match(str(points.get(point_id, {}).get("ref"))):
        import operator_queue_grant as qg  # lazy, only when needed: it loads the size measurement
        qg.check_actor(env, isatty)
    stamp = now or oq._now()
    why = _answer_refusal(points, lines, point_id, quote, grant, stamp)
    if why:
        raise oq.QueueRefused(why)
    fields = {"point_id": point_id, "citaat": quote, "vastgelegd_door": vastgelegd_door}
    if grant:
        fields["grant"] = qg.measure_grant(project_id, points[point_id], stamp)
    return oq.append_line(project_id, "answer", fields, now=stamp, state_dir=state_dir,
                          guard=lambda points, lns: _answer_refusal(points, lns, point_id, quote, grant, stamp))

def _answer_ts(project_id: str, pid: str, state_dir: Optional[Path]) -> Optional[str]:
    return next((r["ts"] for r in oq.answers(project_id, state_dir=state_dir) if r.get("point_id") == pid), None)

def _eval_proposal(src: _Source, pid: str, proposal_id: str) -> tuple:
    """Read approval/expiry evidence; only the terminal CLI can approve (ADR-063)."""
    project_id, state_dir = src.project_id, src.state_dir
    for record in oq.answers(project_id, state_dir=state_dir):
        if record["point_id"] == pid:
            quote = record["citaat"]
            outcome = {"afgewezen": "beantwoord", "later": "vervallen"}.get(quote)
            if outcome is not None:  # Every other answer stays open; no approval is inferred.
                return ("closed", outcome, f"{record['ts']}: {quote}", "t0_namens_operator")
            break
    if not re.fullmatch(_ID, project_id):
        raise ValueError("invalid proposal project id")
    store = (Path(state_dir) if state_dir is not None else src.sdir).resolve() / "daily_metrics" / project_id
    path = ledger_path(store).resolve()
    if path.parent != store:
        raise ValueError("proposal ledger escapes project store")
    events = [e for e in read_events(path)
              if e.get("project_id") == project_id and e.get("proposal_id") == proposal_id]
    if not any(e.get("event") == "proposed" for e in events):
        return ("unknown", f"proposal {proposal_id} missing from {path}")
    for event in events:
        if event.get("event") not in ("proposed", "approved", "expired", "verdict"):
            return ("unknown", f"proposal {proposal_id}: invalid event")
        outcome = {"approved": "beantwoord", "expired": "vervallen"}.get(event.get("event"))
        if outcome is not None:
            if oq.parse_ts(event.get("recorded_at")) is None:
                return ("unknown", f"proposal {proposal_id}: invalid recorded_at")
            return ("closed", outcome, event["recorded_at"], "onbekend")
    return _OPEN

class _Source:
    def __init__(self, project_id: str, sdir: Path, *, now: Optional[str] = None,
                 state_dir: Optional[Path] = None) -> None:
        self.project_id, self.sdir, self.now, self.state_dir, self._conn = project_id, sdir, now, state_dir, None
        self.cap_read: Optional[Dict[str, Any]] = None
        self.actions: Optional[Tuple[Any, str]] = None  # what ``_standing_actions`` gives, once per source

    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            db = self.sdir / tracks_lib.DB_FILENAME
            if not db.is_file():
                raise OSError(f"{tracks_lib.DB_FILENAME} is missing")
            self._conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10.0)
            self._conn.row_factory = sqlite3.Row
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()

    def track_phase(self, track_id: Optional[str]) -> Optional[str]:
        row = self.conn().execute("SELECT phase FROM tracks WHERE track_id = ? AND project_id = ?",
                                  (track_id, self.project_id)).fetchone()
        return row["phase"] if row else None

    def dispatch(self, dispatch_id: str) -> Optional[sqlite3.Row]:
        return self.conn().execute("SELECT * FROM dispatches WHERE dispatch_id = ? AND project_id = ?",
                                   (dispatch_id, self.project_id)).fetchone()

    def promoted_by(self, dispatch_id: str) -> str:
        try:
            row = self.conn().execute(
                "SELECT metadata_json FROM coordination_events WHERE event_type = 'deliverable_promoted' "
                "AND entity_id = ? AND project_id = ? ORDER BY occurred_at DESC LIMIT 1",
                (dispatch_id, self.project_id)).fetchone()
            who = json.loads(row["metadata_json"] or "{}").get("actor_class") if row else None
        except (sqlite3.Error, ValueError, AttributeError):  # vnx-silent-except: the actor is display, the state is the evidence
            return "onbekend"
        return who if isinstance(who, str) and who.strip() else "onbekend"

    def visited_phases(self, track_id: str) -> set:
        rows = self.conn().execute("SELECT to_phase FROM track_phase_history WHERE track_id = ?", (track_id,)).fetchall()
        return {r["to_phase"] for r in rows}

    def config_audit_after(self, key: str, asked_at: str) -> Optional[str]:
        """The ``changed_at`` of a ``project_config_audit`` row after ``asked_at`` for a key that is in ``project_config``."""
        conn = self.conn()
        if conn.execute("SELECT 1 FROM project_config WHERE project_id = ? AND config_key = ?",
                        (self.project_id, key)).fetchone() is None:
            return None
        rows = conn.execute("SELECT changed_at FROM project_config_audit WHERE project_id = ? AND config_key = ? "
                            "ORDER BY id", (self.project_id, key)).fetchall()
        asked = _moment(asked_at)
        return next((r["changed_at"] for r in rows if _moment(r["changed_at"]) > asked), None)

_OPEN = ("open",)
def _eval_dlv(src: _Source, dispatch_id: str) -> tuple:
    row = src.dispatch(dispatch_id)
    phase = src.track_phase(row["track"] if row is not None and "track" in row.keys() else None)
    if row is not None:
        state = row["state"]
        if not isinstance(state, str) or not state.strip():
            return ("unknown", "dispatches.state is empty")
        if state != "proposed":
            return ("closed", "beantwoord", f"dispatches.state={state}", src.promoted_by(dispatch_id))
    if phase == "done":
        return ("closed", "vervallen", "tracks.phase=done", "onbekend")
    return _OPEN if row is not None else ("unknown", "dispatch row is gone and its track is not done")

def _eval_oi(src: _Source, oi_id: str) -> tuple:
    import open_items_manager  # lazy: it resolves paths at import
    items = open_items_manager.read_items(src.sdir).get("items")
    item = next((i for i in items if isinstance(i, dict) and i.get("id") == oi_id), None) if isinstance(items, list) else None
    if item is None:
        return ("unknown", f"{oi_id} is not readable in open_items.json")
    return ("closed", "beantwoord", f"{oi_id}.status={item['status']}", "onbekend") if item.get("status") in OI_ANSWERED else _OPEN

def _moment(text: Any) -> datetime:
    """An ISO instant as an aware datetime; raises ValueError for anything else (an unreadable source)."""
    when = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    return when if when.tzinfo else when.replace(tzinfo=datetime.now().astimezone().tzinfo)

_RANK = {"queued": 0, "active": 1, "done": 2}

def _eval_track(src: _Source, track_id: str, phase: str, point: Dict[str, Any]) -> tuple:
    now = src.track_phase(track_id)
    if now is None:
        return ("unknown", f"track {track_id} is not readable")
    visited = src.visited_phases(track_id) | {now, "queued"}
    if now == "done":
        if phase in visited:
            return ("closed", "beantwoord", f"tracks.phase=done, {phase} visited", "onbekend")
        return ("closed", "vervallen", f"tracks.phase=done without {phase}", "onbekend")
    reached = now == phase if "parked" in (phase, now) else _RANK.get(now, -1) >= _RANK.get(phase, 99)
    return ("closed", "beantwoord", f"tracks.phase={now}", "onbekend") if reached else _OPEN

def _eval_config(src: _Source, key: str, point: Dict[str, Any]) -> tuple:
    changed = src.config_audit_after(key, point["asked_at"])
    return _OPEN if changed is None else ("closed", "beantwoord", f"project_config_audit.changed_at={changed}", "onbekend")

def _eval_verdict(src: _Source, verdict_id: str, point: Dict[str, Any]) -> tuple:
    """The match of source 7 (``read_cap_verdict``), imported: its point for the same ``verdict:`` ref decides."""
    if src.cap_read is None:
        src.cap_read = steering.read_cap_verdict(src.project_id, data_root=src.sdir.parent, now=src.now,
                                                 state_dir=src.state_dir)
    if src.cap_read["dekking"] != "gelezen":
        return ("unknown", f"source 7 unreadable: {src.cap_read['reden']}")
    ledger = oq.read_state(src.project_id, state_dir=src.state_dir)
    if ledger["status"] != "ok":
        return ("unknown", ledger["reason"])
    mine = [p for p in ledger["points"].values() if p["bron"] == 7 and p["ref"] == point["ref"]]
    if not mine:
        return ("unknown", f"source 7 has no point for {point['ref']}")
    state = mine[-1]["state"]
    if state == "open":
        return _OPEN
    return ("closed", state, f"bron 7: {mine[-1]['bewijs']}", "onbekend")

def gh_pr_state(project_id: str, pr: int) -> str:
    """``OPEN``, ``MERGED`` or ``CLOSED`` from ``gh pr view`` in the project's checkout; raises OSError naming why
    for anything else (no checkout, gh fails or times out, an unknown state): unreadable is never a state."""
    repo = project_checkout_path(project_id)
    if repo is None:
        raise OSError(f"no checkout registered for {project_id}")
    try:
        done = subprocess.run(["gh", "pr", "view", str(pr), "--json", "state", "--jq", ".state"], cwd=str(repo),
                              capture_output=True, text=True, timeout=20)
    except subprocess.SubprocessError as exc:
        raise OSError(f"gh pr view {pr}: {type(exc).__name__}") from exc
    state = done.stdout.strip()
    if done.returncode != 0 or state not in ("OPEN", "MERGED", "CLOSED"):
        raise OSError(f"gh pr view {pr}: exit {done.returncode}, state {state[:40]!r}")
    return state

def _eval_pr(src: _Source, number: str, point: Dict[str, Any]) -> tuple:
    """ADR-088 decision 6: an answer closes as beantwoord; a higher revision or a merged/closed PR as vervallen."""
    ts = _answer_ts(src.project_id, point["point_id"], src.state_dir)
    if ts is not None:
        return ("closed", "beantwoord", ts, "t0_namens_operator")
    ledger = oq.read_state(src.project_id, state_dir=src.state_dir)
    if ledger["status"] != "ok":
        return ("unknown", ledger["reason"])
    newer = [p["revisie"] for p in _pr_points(ledger, point["ref"]) if p["revisie"] > point["revisie"]]
    if newer:
        return ("closed", "vervallen", f"replaced by revision {max(newer)}", "onbekend")
    state = gh_pr_state(src.project_id, int(number))
    return _OPEN if state == "OPEN" else ("closed", "vervallen", f"gh pr view {number}: state={state}", "onbekend")

# ADR-115 decision 12: reason -> (the states the point waits in, the state whose count is the point's revisie)
_MSG_WAITS = {"no_ack": (("new",), "new"), "unknown": (("unknown",), "unknown"), "stale": (("taken", "waiting"), "taken")}

def _eval_msg(src: _Source, message_id: str, reason: str, point: Dict[str, Any]) -> tuple:
    """Closes only when the message ledger shows that the message left the state; anything unreadable is unknown."""
    try:
        am = importlib.import_module("agent_messages")
        message = am.read_fold(am.msg_dir()).messages.get(message_id)
    except Exception as exc:  # vnx-silent-except: an unreadable ledger is an unknown line, never a close
        return ("unknown", f"message ledger unreadable ({type(exc).__name__}: {exc})")
    if message is None:
        return ("unknown", f"{message_id} is not in the message ledger")
    states, counted = _MSG_WAITS[reason]
    if message.state in states and message.occurrences.get(counted, 0) <= point["revisie"]:
        return _OPEN
    return ("closed", "beantwoord", f"message ledger: {message_id}.state={message.state}", "onbekend")

def _eval_grant(src: _Source, sha: str, point: Dict[str, Any]) -> tuple:
    """ADR-116: any answer closes as beantwoord, also when it is read after the end; ``expires_at`` as vervallen."""
    ts = _answer_ts(src.project_id, point["point_id"], src.state_dir)
    if ts is not None:
        return ("closed", "beantwoord", ts, "t0_namens_operator")
    try:
        expires_at = _grant_proposal(src.project_id, sha, src.state_dir)[0]
    except RefRefused as exc:
        return ("unknown", str(exc))
    now, end = oq.parse_ts(src.now), oq.parse_ts(expires_at)
    if now is None or end is None:
        return ("unknown", "the reader has no time to compare with expires_at")
    return ("closed", "vervallen", f"expired {expires_at}", "onbekend") if now >= end else _OPEN

def _standing_actions(src: _Source) -> Tuple[Any, str]:
    """``(what stands in the approval ledger, "")``, or ``(None, why)``; the why is a code or a type, never a path."""
    try:
        now = datetime.now(timezone.utc) if src.now is None else oq.parse_ts(src.now)
        if now is None:
            return None, "the reader has no time to judge the approval ledger with"
        point = importlib.import_module("action_point")  # lazy: it imports operator_queue
        where = Path(src.state_dir) if src.state_dir is not None else oq.state_dir_for(src.project_id)
        return point.standing(src.project_id, where, now), ""
    except Exception as exc:  # ActionRefused is a plain Exception: let through, it would stop every other point
        return None, f"the approval ledger gives no answer ({getattr(exc, 'code', type(exc).__name__)})"

def _standing_of(src: _Source, proposal_id: str) -> Tuple[Any, str]:
    """``((proposal, its choices), "")``, or ``(None, why)``; the ledger is read once per source, for all its points."""
    if src.actions is None:
        src.actions = _standing_actions(src)
    picture, why = src.actions
    if picture is None or proposal_id not in picture:
        return None, why or f"{proposal_id} is not in the approval ledger"
    return picture[proposal_id], ""

def _eval_action(src: _Source, proposal_id: str) -> tuple:
    """ADR-118 decision 12: open while the operator has a choice, closed on the state; no answer is never a close."""
    found, why = _standing_of(src, proposal_id)
    if found is None:
        return ("unknown", why)
    proposal, choices = found
    outcome = "vervallen" if proposal.state == "expired" else "beantwoord"
    return _OPEN if choices else ("closed", outcome, f"approval ledger: {proposal_id}.state={proposal.state}", "onbekend")

def _eval_revision(src: _Source, proposal_id: str) -> tuple:
    """ADR-123 decision 7: closed on the new version or on the ``drop``, whatever the setting says by now; else never."""
    found, why = _standing_of(src, proposal_id)
    if found is None:
        return ("unknown", why)
    proposal, shown = found[0], f"approval ledger: {proposal_id}"
    if proposal.successor is not None:
        return ("closed", "vervallen", f"{shown}.successor={proposal.successor}", "onbekend")
    if (proposal.state, proposal.follow_up) == ("rejected", "drop"):
        return ("closed", "beantwoord", f"{shown}.state=rejected, follow_up=drop", "onbekend")
    if importlib.import_module("action_revisions").wants_version(proposal):  # lazy, as ``action_point``
        return _OPEN
    return ("unknown", f"{shown}.state={proposal.state} does not say what became of the new version")

def _evaluate(src: _Source, project_id: str, point: Dict[str, Any], state_dir: Optional[Path]) -> tuple:
    try:
        kind, parts = parse_ref(point["ref"])
    except RefRefused:
        return ("unknown", "ref is not readable")
    try:
        if kind == "proposal":
            return _eval_proposal(src, point["point_id"], parts[0])
        if kind == "rulegap":  # ADR-107: an answer closes it as beantwoord; accept or reject is read from the answer
            ts = _answer_ts(project_id, point["point_id"], state_dir)
            return _OPEN if ts is None else ("closed", "beantwoord", ts, "t0_namens_operator")
        if kind == "antwoord":
            ts = _answer_ts(project_id, point["point_id"], state_dir)
            return _OPEN if ts is None else ("closed", "beantwoord", ts, "t0_namens_operator")
        evaluator = {"dlv": _eval_dlv, "oi": _eval_oi, "track": _eval_track, "config": _eval_config,
                     "verdict": _eval_verdict, "pr": _eval_pr, "msg": _eval_msg, "grant": _eval_grant, "action": _eval_action,
                     "revision": _eval_revision}.get(kind)
        if evaluator in (_eval_track, _eval_config, _eval_verdict, _eval_pr, _eval_msg, _eval_grant):
            return evaluator(src, *parts, point)
        if evaluator:
            return evaluator(src, *parts)
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, oq.QueueRefused, oq.QueueUnreadable, LedgerUnreadable) as exc:  # vnx-silent-except: an unreadable source is an unknown line
        return ("unknown", f"source unreadable ({type(exc).__name__}: {exc})")
    return _OPEN

def _rulegap_closed(lines: List[Dict[str, Any]], pid: str) -> Dict[str, Any]:
    closed = [ln for ln in lines if ln["kind"] == "closed" and ln["point_id"] == pid]
    if not closed:
        raise oq.QueueUnreadable(f"rulegap point {pid} is closed in the state but has no closed line", 0)
    return closed[0]

def rulegap_status(project_id: str, ref: str, *, state_dir: Optional[Path] = None) -> Optional[Tuple[str, Optional[str]]]:
    """ADR-107: ``(status, closed_at)`` of the newest point of a ``rulegap:`` ref: ``open``, ``accepted``, ``rejected``
    or ``expired``; ``closed_at`` is None while open. None when no point exists for the ref. Fails closed: a closed
    point whose answer is not exactly accept or reject raises QueueUnreadable, never a status."""
    if parse_ref(ref)[0] != "rulegap":
        raise RefRefused("rulegap_status takes a rulegap:<role>:<class>:<mechanism> ref")
    state = oq.read_state(project_id, state_dir=state_dir)
    if state["status"] != "ok":
        raise oq.QueueUnreadable(state["reason"], state["line"])
    mine = sorted((p for p in state["points"].values() if p["bron"] == BRON["besluit"] and p["ref"] == ref),
                  key=lambda p: p["revisie"])
    if not mine:
        return None
    point = mine[-1]
    if point["state"] == "open":
        return "open", None
    lines = oq.read_lines(project_id, state_dir=state_dir)
    closed_at = _rulegap_closed(lines, point["point_id"])["ts"]
    if point["state"] == "vervallen":
        return "expired", closed_at
    quotes = [ln["citaat"] for ln in lines if ln["kind"] == "answer" and ln["point_id"] == point["point_id"]]
    verdict = {RULEGAP_ACCEPT: "accepted", RULEGAP_REJECT: "rejected"}.get(quotes[0]) if quotes and point["state"] == "beantwoord" else None
    if verdict is None:
        raise oq.QueueUnreadable(f"rulegap point {point['point_id']}: the close has no accept or reject answer", 0)
    return verdict, closed_at

def _planning_cli() -> Any:
    """``planning_cli`` is imported here, not at module level: it edits ``sys.path`` and loads the track layer on import."""
    try:
        return importlib.import_module("planning_cli")
    except ImportError:  # vnx-silent-except: imported as scripts.lib.operator_queue_ask
        return importlib.import_module("scripts.planning_cli")

def promotion_refusal(src: _Source, point: Dict[str, Any]) -> Optional[str]:
    """Why a promote of this source-1 point is refused today, or None; read-only, never promotes (ADR-056, ADR-076 decision 7)."""
    try:
        kind, parts = parse_ref(point["ref"])
        row = src.dispatch(parts[0]) if kind == "dlv" else None
        if row is None:
            return "onleesbaar: the dispatch row is not readable"
        track_id = row["track"] if "track" in row.keys() else None
        cli, said = _planning_cli(), io.StringIO()
        with contextlib.redirect_stderr(said):
            blocked = bool(track_id) and cli._track_blocks_promotion(src.sdir, src.project_id, parts[0], track_id)
        if blocked:
            return said.getvalue().strip() or f"track {track_id!r} blocks promotion"
        return cli._promotion_refusal(src.sdir, src.project_id, row, track_id)[0]
    except Exception as exc:  # vnx-silent-except: an unreadable gate is a stated reason, never "nothing blocks"
        return f"onleesbaar: {type(exc).__name__}: {exc}"

def read_asked(project_id: str, *, data_root: Optional[Path] = None, now: Optional[str] = None,
               state_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    """One reader dict per source (1, 2, 8); Opens nothing."""
    out = {b: {"bron": b, "dekking": "gelezen", "reden": None, "opened": [], "closed": [], "unknown": []}
           for b in BRON.values()}
    out[1]["weigerreden"] = {}
    state = oq.read_state(project_id, state_dir=state_dir)
    if state["status"] != "ok":
        for result in out.values():
            result.update(dekking="unknown", reden=state["reason"])
        return list(out.values())
    root = Path(data_root) if data_root is not None else resolve_central_data_dir(project_id)
    src = _Source(project_id, root / "state", now=now, state_dir=state_dir)
    try:
        for point in state["points"].values():
            if point["state"] == "open" and point["bron"] in out:
                _apply(src, project_id, point, out[point["bron"]], now, state_dir)
                if point["bron"] == 1 and point["point_id"] not in out[1]["closed"]:
                    out[1]["weigerreden"][point["point_id"]] = promotion_refusal(src, point)
    finally:
        src.close()
    return list(out.values())

def _apply(src: _Source, project_id: str, point: Dict[str, Any], result: Dict[str, Any], now: Optional[str],
           state_dir: Optional[Path]) -> None:
    pid = point["point_id"]
    verdict = _evaluate(src, project_id, point, state_dir)
    if verdict[0] == "closed":
        oq.close_point(project_id, pid, uitkomst=verdict[1], bewijs=verdict[2], beantwoord_door=verdict[3],
                       now=now, state_dir=state_dir)
        result["closed"].append(pid)
        return
    if verdict[0] == "unknown":
        if point["unknown_reden"] != verdict[1]:
            oq.append_line(project_id, "unknown", {"point_id": pid, "reden": verdict[1]}, now=now, state_dir=state_dir)
        result["unknown"].append(pid)
        result.update(dekking="unknown", reden=result["reden"] or verdict[1])

READERS = (("asked", read_asked),)
