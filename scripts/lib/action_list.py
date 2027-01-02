"""``list``: what stands in the approval box now, per project (ADR-118 decisions 5, 7, 12 and 13). It writes no ledger.

A ledger that cannot be read never looks like an empty box: its source says why and ``open_total`` is None."""
from __future__ import annotations

import contextlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import action_ledger as al
import action_ledger_write as w
import action_proof
import action_settings
from action_classes import ActionRefused
from action_output import masked
from operator_queue import state_dir_for
from vnx_ids import PROJECT_ID_RE

FOLLOW_UP = {"revise": "a new version must come", "drop": "stop, no new version"}  # the choices with ``reject``
_LEDGER, _WAITING = "action_proposals.ndjson", (*al._WAITING, "unknown")
_NO_CLOCK = datetime.min.replace(tzinfo=timezone.utc)  # before every limit
_OFFERED = "chain_id class action description content_sha256 content_ref data_class ts expires_at".split()


def _registered() -> List[str]:
    """Every id of the registry, or ``project_unknown``: a row that is passed over would hide a project."""
    raw = None
    try:
        raw = json.loads((Path.home() / ".vnx" / "projects.json").read_bytes().decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        pass  # vnx-silent-except: refused below, because the error may hold a path or a value
    rows = raw["projects"] if isinstance(raw, dict) and isinstance(raw.get("projects"), list) else None
    ids = [row.get("project_id") if isinstance(row, dict) else None for row in rows or ()]
    if rows is None or not all(isinstance(own, str) and PROJECT_ID_RE.fullmatch(own) for own in ids):
        raise ActionRefused("project_unknown")
    return sorted(set(ids))


def _held(ledger: Path) -> bool:
    try:
        os.lstat(ledger)
    except OSError as error:  # with another error nobody can say that there is none, so the folder is shown
        return not isinstance(error, (FileNotFoundError, NotADirectoryError))
    return True


def _strays(known: List[str]) -> List[str]:
    """The folders of the store with a ledger and without a row in the registry."""
    store = Path.home() / ".vnx-data"
    names = w._tried("ledger_unreadable", os.listdir, store) if os.path.lexists(store) else []
    return [masked(os.fsencode(name).decode("utf-8", "replace")) for name in names
            if name not in known and _held(store / name / "state" / _LEDGER)]


def reason(one: al.Proposal, choices: Tuple[str, ...]) -> Optional[str]:
    """Why it waits; only a voided one is ``open`` here, and that has its reason."""
    return "not_claimed" if choices and one.state == "approved" else one.reason


def command(own: str, project_id: str, choice: str, follow_ups: Iterable[str] = tuple(FOLLOW_UP)) -> str:
    """The whole command of one choice; of ``resolve`` it also takes its outcomes together."""
    if choice in ("approve", "reject"):
        line = f"vnx action decide {own} --project {project_id} --decision {choice}"  # ``reject``: one for each
        return line if choice == "approve" else "\n".join(f'{line} --{one} --reason "<text>"' for one in follow_ups)
    return f'vnx action resolve {own} --project {project_id} --outcome {choice} --reason "<text>"'


def _item(own: str, one: al.Proposal, project_id: str, at: datetime, unclaimed_h: int) -> Dict[str, Any]:
    choices = al.waits(one, at, unclaimed_h)
    texts = {**{name: one.offered[name] for name in _OFFERED}, "state": one.state, "state_since": one.state_since,
             "reason": reason(one, choices)}
    own = masked(own)
    each = choices if {"approve", "reject"} & {*choices} else ("|".join(choices),) if choices else ()
    return {"proposal_id": own, "project_id": project_id,
            **{name: None if text is None else masked(text) for name, text in texts.items()},
            "differs_in": [masked(name) for name in one.differs_in], "decisions": list(choices),
            "command": "\n".join(command(own, project_id, one) for one in each) or None}


def _blank(project_id: str, reason: Optional[str], mode: Optional[str]) -> Dict[str, Any]:
    return {"project_id": project_id, "read": "unknown", "reason": reason, "mode": mode, "open_total": None,
            "last_seq": None, "last_repair": None, "proof": None}


def _proof(project_id: str, state_dir: Path, now: datetime) -> Optional[str]:
    try:
        return action_proof.line(project_id, state_dir=state_dir, now=now)
    except Exception as error:  # vnx-silent-except: null is no number of days, stderr names the fault, and the list stands
        why = error.code if isinstance(error, ActionRefused) else type(error).__name__  # never its text
    with contextlib.suppress(OSError):  # a closed stderr leaves the list as it is
        os.write(2, f"vnx action: no proof line for {project_id}: {why}\n".encode())
    return None


def _source(project_id: str, now: datetime) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """The source and all its items. Whatever goes wrong stays with this source, and then it has no items."""
    state_dir, items = state_dir_for(project_id), []
    settings = action_settings.read(project_id, state_dir)
    source = _blank(project_id, None, settings.mode)
    try:
        held, swept = w.at_now(state_dir / _LEDGER, project_id, now)
        source.update(last_seq=held.last_seq, last_repair=held.last_repair)
        if held.code:
            raise ActionRefused(held.code)
        at = al._parse_ts(w._stamp(held.last_ts, now)) if swept else _NO_CLOCK
        items = [_item(own, one, project_id, at, settings.unclaimed_h)
                 for own, one in (swept or held).proposals.items()]
        if swept:
            source.update(read="read", open_total=sum(bool(item["decisions"]) for item in items),
                          proof=_proof(project_id, state_dir, now))
        else:
            source.update(read="partial", reason="clock_went_back")
    except ActionRefused as error:
        source["reason"] = error.code
    except Exception:  # the source says it, and the other sources are still shown
        source["reason"] = "internal_error"
    if settings.mode == "off":
        source["read"] = "off"
    return source, items


def answer(project: Optional[str], *, closed: bool, now: datetime) -> Dict[str, Any]:
    """The answer of decision 12 for one project, or for all with None. A lost ``ts`` sorts first; ``n`` ends a tie."""
    known = _registered()
    if project is not None and project not in known:
        raise ActionRefused("project_unknown")
    found = [_source(own, now) for own in (known if project is None else [project])]
    if project is None:
        found += [(_blank(own, "project_unknown", None), []) for own in _strays(known)]
    sources = [one for _, _, one in sorted((one["project_id"], n, one) for n, (one, _) in enumerate(found))]
    shown = enumerate(item for _, own in found for item in own if closed or item["state"] in _WAITING)
    items = [one for *_, one in sorted((one["ts"] or "", one["proposal_id"], n, one) for n, one in shown)]
    asked = [source for source in sources if source["read"] != "off"]
    total = sum(bool(item["decisions"]) for item in items) if all(one["read"] == "read" for one in asked) else None
    out = {"items": items, "sources": sources, "open_total": total}
    if asked and all(one["read"] == "unknown" for one in asked):
        out.update(ok=False, code=asked[0]["reason"], detail=asked[0]["reason"])
    return out
