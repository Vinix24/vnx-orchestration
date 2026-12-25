"""The Claude Code adapter of the turns ledger (ADR-121, part 2): session files in, pointers out, never text. ``typed``
needs every mark of a person, as measured on CLI 2.1.351 to 2.1.357; what the rules do not know is ``unknown``."""
from __future__ import annotations

import json
import os
import re
import stat
import sys
import time
from dataclasses import replace
from datetime import datetime, timezone
from itertools import islice
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Set, Tuple

import agent_turns as at
from dispatch_start import probe_process_started_at
from operator_steering_source import BASH_INPUT, PASTED, SYSTEM_TAGS, is_automatic
from permission_account_dirs import account_dirs
from permission_events_sources import default_account_configs, origin_of, resolve_account_checked
from t0_rotation_delivery import ends_turn, normalise

HARNESS, OPENINGS_FILE = "claude_code", "automatic_openings.json"
MAX_AGE_S = 14 * 86400
LEAVE_OUT_WORKERS = True  # hundreds of builder sessions would bury the list; the contract test sets this to False
HEAD_LINES, TAIL_BYTES = 50, 262144
COMMAND_TAG, OUTPUT_TAGS = "<command-", ("<local-command-", "<bash-stdout", "<bash-stderr")
_AUTOMATIC_TAGS = tuple(tag for tag, _reason in SYSTEM_TAGS)
_WARNED: Set[Path] = set()
Openings = Optional[Tuple[str, ...]]  # None: the list could not be read


def _parse(raw: bytes) -> Optional[Dict[str, Any]]:
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):  # vnx-silent-except: None; read_turns raises format_unknown on it
        return None
    return value if isinstance(value, dict) else None


def _dict(value: Any) -> Dict[str, Any]:  # only to look for a positive mark: an absent holder has none
    return value if isinstance(value, dict) else {}


def _blocks(line: Mapping[str, Any]) -> List[Dict[str, Any]]:
    content = _dict(line.get("message")).get("content")
    return [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []


def _cwd_and_owner(file: Path) -> Tuple[Optional[Path], Any]:
    """The folder from the first lines, and the owner from the first or the last lines: it is repeated all along."""
    try:
        head = [_dict(_parse(raw)) for _after, raw in islice(at.read_lines(file, None), HEAD_LINES)]
        cwd = next((c for c in (line.get("cwd") for line in head) if isinstance(c, str) and os.path.isabs(c)), None)
        owners = [line.get("accountUuid") for line in head if line.get("type") == "session-owner"]
        if not owners:
            with open(file, "rb") as handle:
                handle.seek(max(0, os.fstat(handle.fileno()).st_size - TAIL_BYTES))
                tail = [_dict(_parse(raw)) for raw in handle.read().split(b"\n") if b"session-owner" in raw]
            owners = [line.get("accountUuid") for line in tail if line.get("type") == "session-owner"]
    except (at.NotRead, OSError):  # vnx-silent-except: without a cwd read_turns raises, with the code of the cause
        return None, None
    return cwd and Path(cwd), owners[0] if owners else None


def _listed(folder: Path, failures: List[OSError]) -> List[Path]:
    try:
        return sorted(folder.iterdir())
    except OSError as exc:  # an account without sessions and a file beside the project folders are no failure
        failures += [] if isinstance(exc, (FileNotFoundError, NotADirectoryError)) else [exc]
        return []


def _recent_files() -> Iterator[Path]:
    """The real path of every recent session file. A folder or file that cannot be looked at raises, after the rest."""
    failures, seen, oldest = [], set(), time.time() - MAX_AGE_S
    projects = [p for folder in account_dirs().values() for p in _listed(folder / "projects", failures)]
    for real in (Path(os.path.realpath(f)) for p in projects for f in _listed(p, failures) if f.suffix == ".jsonl"):
        try:
            info = real.stat()
        except OSError as exc:
            failures += [] if isinstance(exc, FileNotFoundError) else [exc]
            continue
        if real not in seen and stat.S_ISREG(info.st_mode) and info.st_mtime >= oldest:
            seen.add(real)
            yield real
    if failures:
        raise failures[0]


def discover() -> Iterator[at.Session]:
    configs = default_account_configs()
    for file in _recent_files():
        if not LEAVE_OUT_WORKERS or origin_of(file.parent.name) != "worker":
            cwd, owner = _cwd_and_owner(file)
            yield at.Session(HARNESS, file.stem, file, cwd, resolve_account_checked(owner, configs)[0])


def _life(pid: Any, recorded: Any) -> str:
    """``alive`` only with the recorded start time. The CLI may write that in UTC and ``ps`` answers in local time, so
    both forms count. A pid with another start time is another process: that does not prove what became of this one."""
    if type(pid) is not int or pid <= 0 or not isinstance(recorded, str):
        return "unknown"
    state, started = probe_process_started_at(pid)
    if state != "alive" or not started:
        return "dead" if state == "dead" else "unknown"
    try:
        utc = time.asctime(time.gmtime(time.mktime(time.strptime(started, "%a %b %d %H:%M:%S %Y"))))
    except (ValueError, OverflowError):  # vnx-silent-except: then only the form of ps itself can match
        utc = started
    return "alive" if " ".join(recorded.split()) in (" ".join(started.split()), " ".join(utc.split())) else "unknown"


def _processes(only: Optional[str] = None) -> Dict[str, Tuple[str, Any]]:
    """session_id -> (liveness, status). A process file also holds a secret: nothing but the four fields is taken."""
    found, rank = {}, ("dead", "unknown", "alive").index
    for folder in account_dirs().values():
        for file in _listed(folder / "sessions", []):  # a session without a process file is unknown
            if not re.fullmatch(r"[0-9]+\.json", file.name) or file.is_symlink():
                continue
            try:
                data = _dict(_parse(file.read_bytes()))
            except OSError:  # vnx-silent-except: unknown, as without the file
                continue
            pid, started, session, status = (data.get(n) for n in ("pid", "procStart", "sessionId", "status"))
            if not isinstance(session, str) or (only and session != only):
                continue
            new, old = (_life(pid, started), status), found.get(session, ("dead", None))  # resumed: two files
            found[session] = new if rank(new[0]) >= rank(old[0]) else old
    return found


def liveness() -> Mapping[str, str]:
    return {session: life for session, (life, _status) in _processes().items()}


def _openings() -> Openings:
    """The fixed openings of scripts that type on this machine; ``None`` when the list is there and is not valid."""
    path = at.turns_dir() / OPENINGS_FILE
    try:
        found = json.loads(path.read_bytes())
    except FileNotFoundError:
        return ()
    except (OSError, ValueError, RecursionError):  # vnx-silent-except: warned about below, and None proves nothing typed
        found = None
    if isinstance(found, list) and len(found) <= 50 and all(isinstance(o, str) and 3 < len(o) <= 80 for o in found):
        return tuple(found)
    if path not in _WARNED:  # once per process, not once per session
        _WARNED.add(path)
        print(f"warning: {path} is not a valid list of openings: no question counts as typed", file=sys.stderr)
    return None


def _text(content: Any) -> Optional[str]:
    if isinstance(content, list):
        return "\n".join(b["text"] for b in content if isinstance(b, dict) and isinstance(b.get("text"), str))
    return content if isinstance(content, str) else None


def line_text(raw: bytes) -> Optional[str]:
    """The text of one raw question or answer line, else None. It does not mask: the caller masks."""
    line = _parse(raw)
    if line is None:
        return None
    holder, text = _dict(line.get("attachment")), None
    if line.get("type") == "attachment" and holder.get("type") == "queued_command":
        text = _text(holder.get("prompt"))
    elif line.get("type") == "user":
        text = _text(_dict(line.get("message")).get("content"))
    elif line.get("type") == "assistant":
        text = _text([block for block in _blocks(line) if block.get("type") == "text"])
    return text if text and text.strip() else None


def session_folder(file: Path) -> Optional[Path]:
    """The folder in which the session of this file runs, as ``discover`` finds it; None when the file does not say."""
    return _cwd_and_owner(file)[0]


def _by_text(text: str, openings: Tuple[str, ...]) -> Optional[str]:
    """``automatic`` or ``unknown`` when a rule knows the text, else None."""
    text = text.strip()
    command = text.startswith(COMMAND_TAG)
    line = normalise(text) if command else text
    own = PASTED.sub("", line).strip()
    if line.startswith(openings) or is_automatic(own):
        return "automatic"
    if command or own.startswith(BASH_INPUT):
        return "unknown"  # perhaps of the operator: not lost, and no proof that he read an answer
    return "automatic" if own.startswith(_AUTOMATIC_TAGS) else None


def _origin(line: Mapping[str, Any], in_worker_folder: bool, openings: Openings) -> Optional[str]:
    """The origin of the question on this line, or None when the line asks nothing."""
    holder, meta = _dict(line.get("attachment")), line.get("isMeta")
    kind = _dict(holder.get("origin") or line.get("origin")).get("kind")
    scheduled, source = line.get("turnOrigin") == "scheduled", line.get("promptSource")
    if line.get("isSidechain"):
        return None
    if line.get("type") == "attachment" and holder.get("type") == "queued_command":
        text, person = _text(holder.get("prompt")), holder.get("commandMode", line.get("commandMode")) == "prompt"
    elif line.get("type") == "user":
        text, person = _text(_dict(line.get("message")).get("content")), source in ("typed", "queued")
        if (line.get("isCompactSummary") or any(b.get("type") == "tool_result" for b in _blocks(line))
                or (text or "").lstrip().startswith(OUTPUT_TAGS) or (meta and kind is None and not scheduled)):
            return None
    else:
        return None
    if in_worker_folder or (line.get("entrypoint") == "sdk-cli" and source == "sdk"):
        return "worker"
    if scheduled or kind in ("peer", "task-notification"):
        return "automatic"
    if text is None or openings is None:
        return "unknown"
    return _by_text(text, openings) or ("typed" if kind == "human" and person and not meta else "unknown")


def _asked_at(line: Mapping[str, Any]) -> Any:
    """When it was typed. A question from the queue has a ``timestamp`` after the answer that nobody had seen yet."""
    sent = line.get("sentAtMs", _dict(line.get("attachment")).get("sentAtMs"))
    if sent is None:
        return line.get("timestamp")
    try:
        return datetime.fromtimestamp(sent // 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") + f".{sent % 1000:03d}Z"
    except (TypeError, ValueError, OverflowError, OSError):  # a text or a float has no such form
        raise at.NotRead("format_unknown") from None


class _Turn:
    def __init__(self) -> None:
        self.questions: List[at.Turn] = []
        self.answer: Dict[str, Any] = {}  # of the last line with text
        self.asks: Set[str] = set()  # choices the operator has not made yet

    def note(self, line: Mapping[str, Any], ref: at.Ref) -> None:
        if line.get("isSidechain"):
            return
        blocks = _blocks(line)
        if line.get("type") == "user":
            self.asks -= {str(b.get("tool_use_id")) for b in blocks if b.get("type") == "tool_result"}
        elif line.get("type") == "assistant":
            self.asks |= {str(b.get("id")) for b in blocks if b.get("name") == "AskUserQuestion"}
            if any(b.get("type") == "text" and isinstance(b.get("text"), str) and b["text"].strip() for b in blocks):
                self.answer = {"answered_at": line.get("timestamp"), "answer_ref": ref, "state": "answered"}

    def ended(self) -> List[at.Turn]:
        return [replace(question, **self.answer) for question in self.questions]

    def running(self, session_id: str) -> List[at.Turn]:
        life, status = _processes(session_id).get(session_id, ("unknown", None))
        waits = self.asks or (life == "alive" and status == "waiting")
        state = "waiting_for_operator" if waits else "busy" if life == "alive" else "unknown"
        return [replace(question, state=state) for question in self.questions]


def read_turns(session: at.Session, position: Optional[at.Position]) -> at.Batch:
    """Every turn after ``position``; the new position stays before the first question of a turn that still runs."""
    if session.cwd is None:
        next(at.read_lines(session.file, None), None)  # a file that is gone or closed to us has its own code
        raise at.NotRead("format_unknown")
    agent, project = at.agent_for(session.cwd)
    worker, openings = origin_of(session.file.parent.name) == "worker", _openings()
    turns: List[at.Turn] = []
    done, turn = position or at.Position(), _Turn()
    for after, raw in at.read_lines(session.file, position):
        line, ref = _parse(raw), at.Ref(str(session.file), after.line, after.last_line_sha256)
        if line is None:
            raise at.NotRead("format_unknown")
        if ends_turn(line):
            turns, turn = turns + turn.ended(), _Turn()
        else:
            origin = _origin(line, worker, openings)
            if origin is not None:
                turn.questions.append(at.Turn(
                    HARNESS, session.session_id, line.get("uuid"), session.account, agent, project, _asked_at(line),
                    None, origin, "unknown", ref, None))
            turn.note(line, ref)
        done = done if turn.questions else after
    return at.Batch((*turns, *(turn.running(session.session_id) if turn.questions else ())), done)
