"""One round over the agent sessions of this machine (ADR-121, part 2), called by ``vnx msg sweep``. Off by default:
it runs only when the turns folder holds a file ``enabled``."""
from __future__ import annotations

import importlib
import json
import os
import stat
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Tuple

import agent_turns as at
from atomic_io import atomic_write_json

ADAPTERS = ("agent_turns_claude", "agent_turns_codex")
SWITCH, ORDER_FILE = "enabled", "read_order.json"
ROUND_S, _clock = 20.0, time.monotonic


def enabled() -> bool:
    """Only an absent folder or file is off; one that cannot be looked at raises."""
    try:
        return stat.S_ISREG(os.stat(at.turns_dir() / SWITCH).st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False


def _code(exc: Exception) -> str:
    return exc.code if isinstance(exc, at.NotRead) else (
        "file_unreadable" if isinstance(exc, OSError) else "format_unknown")


def _last_reads(path: Path) -> Dict[str, str]:
    """When each session was last tried. It decides the order of a round and nothing else."""
    try:
        return {name: ts for name, ts in dict(json.loads(path.read_bytes())).items() if isinstance(ts, str)}
    except (OSError, ValueError, TypeError, RecursionError):  # vnx-silent-except: then every session is equally old
        return {}


def _to_write(turns: Tuple[at.Turn, ...], known: Mapping[at.Key, at.Turn]) -> Tuple[at.Turn, ...]:
    """Without the finished automatic turns, but with the newest one and with one the ledger holds as unfinished."""
    automatic = [turn.key for turn in turns if turn.origin == "automatic"]
    return tuple(turn for turn in turns if turn.origin != "automatic" or turn.state != "answered"
                 or turn.key == automatic[-1] or turn.key in known)


def _agent(session: at.Session) -> str:
    try:
        return at.agent_for(session.cwd)[0] or at.NO_ROLE
    except at.NotRead:  # vnx-silent-except: read_turns raises the same and it is booked there
        return at.NO_ROLE


class _Round:
    def __init__(self, held: at.Writer, now: datetime) -> None:
        self.held, self.now, self.known, self.turns = held, now, held.fold(), 0
        self.read, self.left = set(), set()  # agents; one with a session that is left over is not read
        self.not_read, self._failed_at = {}, {}

    def sessions(self) -> List[Tuple[Any, at.Session]]:
        found: List[Tuple[Any, at.Session]] = []
        for name in ADAPTERS:
            try:
                module = importlib.import_module(name)
                found.extend((module, session) for session in module.discover())  # keeps what came before a failure
            except Exception as exc:  # booked: the sweep line names the adapter
                absent = isinstance(exc, ModuleNotFoundError) and exc.name == name
                self.not_read[name] = "adapter_absent" if absent else _code(exc)
            else:
                self.read |= {name} & set(self.known.not_read)  # takes back what an earlier round said
        return found

    def session(self, module: Any, session: at.Session) -> None:
        """A failure of the session is booked; only a ledger that cannot be written ends the round."""
        try:
            batch = module.read_turns(session, self.known.positions.get((session.harness, session.session_id)))
            batch = at.Batch(_to_write(batch.turns, self.known.turns), batch.position)
        except Exception as exc:  # booked: the sweep line names the agent
            return self._fail(session, _code(exc))
        try:
            self.held.batch(session, batch, now=self.now)
        except ValueError:  # the ledger refused a field
            return self._fail(session, "format_unknown")
        self.turns += sum(self.known.turns.get(turn.key) != turn for turn in batch.turns)
        self.read.add(_agent(session))

    def _fail(self, session: at.Session, code: str) -> None:
        agent, changed = _agent(session), 0
        try:
            changed = os.stat(session.file).st_mtime_ns
        except OSError:  # vnx-silent-except: only for the choice between two codes; the failure is booked below
            pass
        if changed >= self._failed_at.get(agent, 0):  # of more than one, the file that changed last
            self._failed_at[agent], self.not_read[agent] = changed, code


def run(directory: Path, *, now: datetime) -> Dict[str, Any]:
    """Read what changed and write it. What does not fit in ``ROUND_S`` waits: the next round reads the oldest first,
    and an agent with such a session is neither read nor not read in this round."""
    if not enabled():
        return {"turns": 0, "not_read": 0, "busy": False, "enabled": False}
    deadline, path = _clock() + ROUND_S, Path(directory) / ORDER_FILE
    try:
        with at.writer(directory, wait_s=0) as held:
            round_, before, tried = _Round(held, now), _last_reads(path), {}
            named = [(f"{s.harness} {s.session_id}", module, s) for module, s in round_.sessions()]
            for _since, number in sorted((before.get(entry[0], ""), n) for n, entry in enumerate(named)):
                name, module, session = named[number]
                if tried and _clock() >= deadline:  # one session at least, so every round gets further
                    round_.left.add(_agent(session))
                    continue
                round_.session(module, session)
                tried[name] = now.astimezone(timezone.utc).isoformat()
            atomic_write_json(path, {**{n: before[n] for n, _m, _s in named if n in before}, **tried})
            held.sweep(sorted(round_.read - round_.left - set(round_.not_read)), round_.not_read, now=now)
    except at.Busy:
        return {"turns": 0, "not_read": 0, "busy": True, "enabled": True}
    return {"turns": round_.turns, "not_read": len(round_.not_read), "busy": False, "enabled": True}
