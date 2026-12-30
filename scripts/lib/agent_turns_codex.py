"""The Codex adapter of the turns ledger (ADR-121, part 3): rollout files in, pointers out, never text. ``typed`` needs
every mark of a person, as measured on 1555 files on 2026-12-25; what the rules do not know is ``unknown``."""
from __future__ import annotations

import json
import os
import stat
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional

import agent_turns as at
from operator_steering_source import is_automatic

HARNESS = "codex"
MAX_AGE_S = 14 * 86400
LEAVE_OUT_WORKERS = True  # 1541 of 1558 measured sessions, read by nobody; the contract test sets this to False
TEXT_PART = {"user": "input_text", "assistant": "output_text"}  # `developer` is the harness speaking
INTERACTIVE, BY_HAND = ("cli", "vscode"), ("user", "queue")
STARTS, COMPLETES, ABORTS = "task_started", "task_complete", "turn_aborted"


def _parse(raw: bytes) -> Optional[Dict[str, Any]]:
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):  # vnx-silent-except: None; read_turns raises format_unknown on it
        return None
    return value if isinstance(value, dict) else None


def _dict(value: Any) -> Dict[str, Any]:  # only to look for a positive mark: an absent holder has none
    return value if isinstance(value, dict) else {}


def _message(line: Mapping[str, Any]) -> Dict[str, Any]:
    """The payload of a message of the user or the assistant, else an empty one."""
    payload = _dict(line.get("payload"))
    is_message = line.get("type") == "response_item" and payload.get("type") == "message"
    return payload if is_message and payload.get("role") in ("user", "assistant") else {}


def _parts(message: Mapping[str, Any]) -> List[Dict[str, Any]]:
    content = message.get("content")
    return [_dict(part) for part in content] if isinstance(content, list) else []


def _text(message: Mapping[str, Any]) -> Optional[str]:
    kind = TEXT_PART.get(message.get("role", ""))
    texts = [part.get("text") for part in _parts(message) if part.get("type") == kind]
    if not all(isinstance(text, str) for text in texts):
        return None
    text = "\n".join(texts)
    return text if text.strip() else None


def line_text(raw: bytes) -> Optional[str]:
    """The text of one raw question or answer line; ``None`` for any other line, for one without text and for one that
    is no JSON. It is not masked: the caller masks it before it shows it."""
    return _text(_message(_dict(_parse(raw))))


def _meta(file: Path) -> Optional[Dict[str, Any]]:
    """The payload of the ``session_meta`` on the first line, or ``None``. A file that cannot be read raises."""
    first = next(at.read_lines(file, None), None)
    line = _dict(_parse(first[1])) if first else {}
    payload = _dict(line.get("payload"))
    known = line.get("type") == "session_meta" and isinstance(payload.get("id"), str) and payload["id"]
    return payload if known else None


def _folder(meta: Mapping[str, Any]) -> Optional[Path]:
    cwd = meta.get("cwd")
    return Path(cwd) if isinstance(cwd, str) and os.path.isabs(cwd) else None


def session_folder(file: Path) -> Optional[Path]:
    """The folder the session started in; ``None`` when the first line is no ``session_meta`` or names no absolute
    folder. A file that is gone or cannot be read raises ``NotRead``: that is not a session without a folder."""
    return _folder(_meta(file) or {})


def _is_worker(source: Any) -> bool:
    """A review seat or a builder. Only a positive mark counts: a session with a source nobody knows is shown."""
    return source == "exec" or "subagent" in _dict(source)


def _sessions_dir() -> Path:
    base = os.environ.get("CODEX_HOME") or ""
    return Path(os.path.realpath((Path(base).expanduser() if base else Path.home() / ".codex") / "sessions"))


def discover() -> Iterator[at.Session]:
    """Every recent rollout file that is a session of no worker. What cannot be looked at raises, after the rest."""
    failures: List[Exception] = []
    seen, oldest = set(), time.time() - MAX_AGE_S
    for folder, _folders, names in os.walk(_sessions_dir(), onerror=failures.append):
        for name in sorted(n for n in names if n.startswith("rollout-") and n.endswith(".jsonl")):
            file = Path(os.path.realpath(os.path.join(folder, name)))
            try:
                info = file.stat()
                if file in seen or not stat.S_ISREG(info.st_mode) or info.st_mtime < oldest:
                    continue
                seen.add(file)
                meta = _meta(file)
            except (OSError, at.NotRead) as exc:
                failures.append(exc)
                continue
            if meta is not None and not (LEAVE_OUT_WORKERS and _is_worker(meta.get("source"))):
                yield at.Session(HARNESS, meta["id"], file, _folder(meta), "unknown")  # no account slot of ADR-090
    for failure in failures:  # no sessions folder yet, or a file that was removed meanwhile, is no failure
        if not isinstance(failure, FileNotFoundError) and getattr(failure, "code", None) != "file_gone":
            raise failure


def liveness() -> Mapping[str, str]:
    # No process file of a session was found on 2026-12-25, so nothing tells a live session from a dead one.
    return {session.session_id: "unknown" for session in discover()}


def _origin(line: Mapping[str, Any], source: Any, trigger: Any) -> Optional[str]:
    """The origin of the question on this line, or None when the line asks nothing."""
    message = _message(line)
    text = _text(message)
    if message.get("role") != "user" or _dict(line.get("metadata")).get("user_input_order") is None:
        return None
    if _is_worker(source) or trigger == "exec":
        return "worker"
    if (text or "").lstrip().startswith(("<", "#")):
        return "unknown"  # looks like a tag of the harness or an instructions file, but the order says it was sent
    parts = _parts(message)
    if text is None and not (parts and all(part.get("type") == "input_image" for part in parts)):
        return "unknown"  # no text that can be read, and not just a picture either
    if is_automatic((text or "").strip()):
        return "automatic"
    return "typed" if source in INTERACTIVE and trigger in BY_HAND else "unknown"


class _Turn:
    def __init__(self, turn_id: Optional[str] = None, trigger: Any = None) -> None:
        self.turn_id, self.trigger = turn_id, trigger
        self.questions: List[at.Turn] = []
        self.answer: Dict[str, Any] = {}  # of the last assistant message with text

    def ended(self) -> List[at.Turn]:
        """An answer above a question is not its answer: that question came in while the turn ran."""
        return [replace(q, **self.answer) if self.answer and self.answer["answer_ref"].line > q.question_ref.line
                else q for q in self.questions]


def _event(line: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """The payload of a line that starts or ends a turn. Without the id of its turn it proves nothing."""
    payload = _dict(line.get("payload"))
    if line.get("type") != "event_msg" or payload.get("type") not in (STARTS, COMPLETES, ABORTS):
        return None
    if not isinstance(payload.get("turn_id"), str) or not payload["turn_id"]:
        raise at.NotRead("format_unknown")
    return payload


def read_turns(session: at.Session, position: Optional[at.Position]) -> at.Batch:
    """Every turn after ``position``. The new position stays before the start of a turn that has no end yet, because
    that line holds who started it."""
    if next(at.read_lines(session.file, None), None) is None:
        return at.Batch((), at.Position())  # the first line is not whole yet, so nothing is known to be wrong
    meta = _meta(session.file)
    if meta is None or session.cwd is None:
        raise at.NotRead("format_unknown")
    agent, project = at.agent_for(session.cwd)
    turns: List[at.Turn] = []
    done = before = position or at.Position()
    turn: Optional[_Turn] = None
    for after, raw in at.read_lines(session.file, position):
        line, ref = _parse(raw), at.Ref(str(session.file), after.line, after.last_line_sha256)
        before = before if after.line > 1 else at.Position()  # a changed file is read again from its start
        if line is None:
            raise at.NotRead("format_unknown")
        event = _event(line)
        if event and event["type"] == STARTS:
            turns += turn.questions if turn else []  # the turn before it never got its end, so it has no answer
            turn = _Turn(event["turn_id"], _dict(event.get("turn_attribution")).get("turn_trigger"))
            done = before
        elif event and turn and event["turn_id"] == turn.turn_id:
            turns, turn = turns + (turn.ended() if event["type"] == COMPLETES else turn.questions), None
        origin = _origin(line, meta.get("source"), turn and turn.trigger)
        if origin is not None:
            question_id = line["payload"].get("id")
            if not isinstance(question_id, str) or not question_id:
                raise at.NotRead("format_unknown")
            if turn is None:  # a question outside a turn: open until the next start, and never answered
                turn, done = _Turn(), before
            turn.questions.append(at.Turn(
                HARNESS, session.session_id, question_id, session.account, agent, project, line.get("timestamp"),
                None, origin, "unknown", ref, None))
        elif turn and _message(line).get("role") == "assistant" and _text(_message(line)):
            turn.answer = {"answered_at": line.get("timestamp"), "answer_ref": ref, "state": "answered"}
        done, before = done if turn else after, after
    return at.Batch((*turns, *(turn.questions if turn else ())), done)
