"""The launcher pointers, their history and the repair of a write that stopped halfway (ADR-111 decisions 2 and 3).

The stub ``scripts/launchd/vnx_pinned_launcher_stub.sh`` reads both pointers at every start; only this module writes
them. Every function takes the store root (``~/.vnx-system`` in production), and none has a default for it.
"""
from __future__ import annotations

import contextlib
import fcntl
import os
import secrets
import stat
import time
from collections import namedtuple
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterator, List, Mapping, Optional, Tuple

from atomic_io import atomic_write_text
from ndjson_io import TORN_TAIL_CLOSED, read_ndjson_strict_bytes
from state_writer import append_locked, rewrite_locked

TREE, CANARY, LOCK = "bin/launcher-tree", "bin/launcher-canary", "bin/.launcher.lock"
HISTORY = "state/launcher-history.ndjson"
RUNS = "state/launcher-canary-runs.ndjson"  # the evidence of the canary (ADR-111 decision 4)
LAUNCHER = "scripts/launchd/vnx_pinned_launcher.sh"
# The one job that takes a candidate first (ADR-111 decision 3), as the stub compares it with its first two arguments.
CANARY_PAIR = {"project_id": "vnx-dev", "script": "scripts/cleanup_reviewed_worktrees.py"}
KINDS, KEPT_PROMOTIONS = ("release", "migration"), 3
ARGUMENTS = {"install": {"tree"}, "stage": {"tree", "kind", "project_id", "script"},
             "promote": set(), "cancel": set(), "rollback": set()}
FINISHED = ("done", "finished")  # the two ends that say the pointer was written
_FIELDS = ("at", "phase", "action", "kind", "staging_id", "old_tree", "new_tree")
Row = Dict[str, Optional[str]]
Canary = namedtuple("Canary", "staging_id tree staged_at project_id script kind")  # the six keys of the file
_State = namedtuple("_State", "rows tree canary")


class LauncherStateError(Exception):
    """A refusal: the action cannot be done from the present state, or its arguments are wrong."""


class LauncherFileInvalid(LauncherStateError):
    """A pointer file or the history cannot be used; ``path`` names the file and ``reason`` says why."""

    def __init__(self, path: Path, reason: str):
        super().__init__(f"{path} {reason}")
        self.path, self.reason = path, reason


class LauncherLocked(LauncherStateError):
    """The lock is held by another process, or the caller of a write does not hold it."""


def _present(path: Path) -> bool:
    """Whether there is an entry, a dead link included. A folder that cannot be searched is not "nothing there"."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise LauncherFileInvalid(path, f"cannot be read: {exc}") from exc
    return True


def _lines(path: Path) -> List[str]:
    """The lines of a pointer file as the stub reads them: the last one may lack its newline."""
    try:
        if not stat.S_ISREG(os.stat(path).st_mode):
            raise OSError("it is not a file")
        lines = path.read_bytes().decode("utf-8").split("\n")
    except (OSError, UnicodeDecodeError) as exc:
        raise LauncherFileInvalid(path, f"cannot be read: {exc}") from exc
    return lines if lines[-1] else lines[:-1]


def _text(value: object) -> bool:
    """A value that a pointer file can hold: on one line, without a space in front."""
    return isinstance(value, str) and value != "" and value.isprintable() and not value[0].isspace()


def _check_release(store: Path, name: str, source: Path) -> None:
    """``check_tree`` of the stub, and the exact folder name: a disk that ignores case would let ``V1`` through."""
    if not _text(name) or name == "." or ".." in name or "/" in name:
        raise LauncherFileInvalid(source, f"names {name!r}, which is not a release name")
    versions = store / "versions"
    try:
        release = (versions / name).resolve(strict=True)
        if release.parent != versions.resolve(strict=True) or name not in os.listdir(versions):
            raise OSError(f"it is not a folder directly under {versions}")
        if not stat.S_ISREG(os.stat(release / LAUNCHER).st_mode):
            raise OSError("the launcher is not a file")
    except (OSError, RuntimeError) as exc:  # RuntimeError: a loop of links, before Python 3.13
        raise LauncherFileInvalid(source, f"names {name!r}, which is no release with {LAUNCHER}: {exc}") from exc


def read_tree(store: Path) -> str:
    """The release in ``launcher-tree``. Whatever makes the stub refuse to start raises ``LauncherFileInvalid``."""
    path = Path(store) / TREE
    lines = _lines(path)
    if len(lines) != 1 or not lines[0]:
        raise LauncherFileInvalid(path, "must hold exactly one line with a release name")
    _check_release(Path(store), lines[0], path)
    return lines[0]


def read_canary(store: Path) -> Optional[Canary]:
    """The staged candidate, or None without a file. A file that the stub ignores or refuses is invalid here."""
    path, found = Path(store) / CANARY, {}
    if not _present(path):
        return None
    for line in _lines(path):
        name, equals, value = line.partition("=")
        if (not equals or name not in Canary._fields or name in found or not _text(value)
                or (name == "kind" and value not in KINDS)):
            raise LauncherFileInvalid(path, f"holds an unknown key, a repeated key or an invalid value: {line!r}")
        found[name] = value
    if len(found) != len(Canary._fields):
        raise LauncherFileInvalid(path, f"misses {sorted(set(Canary._fields) - set(found))}")
    canary = Canary(**found)
    _check_release(Path(store), canary.tree, path)
    return canary


def _fits(row: object, before: Optional[Row]) -> bool:
    """Whether ``row`` is a history line that can follow ``before``: an end stands right after its own intent."""
    if not isinstance(row, dict) or set(row) != set(_FIELDS) or not _text(row["at"]):
        return False
    action, kind, staging_id, old, new = (row[name] for name in _FIELDS[2:])
    values = (action in tuple(ARGUMENTS) and (new is None if action == "cancel" else _text(new))
              and (_text(old) or (old is None and action in ("install", "stage")))
              and ((kind, staging_id) == (None, None) if action == "install" else kind in KINDS and _text(staging_id)))
    is_open = before is not None and before["phase"] == "intent"
    if row["phase"] == "intent":
        return values and not is_open
    same = is_open and all(row[name] == before[name] for name in _FIELDS[2:])
    return values and same and row["phase"] in ("put_back", *FINISHED)


def _read_history(store: Path) -> List[Row]:
    """Every complete line. A last line without its newline was not written; any other bad line refuses them all."""
    path = store / HISTORY
    if not _present(path):
        return []
    try:
        data = path.read_bytes()
        rows = read_ndjson_strict_bytes(data[:data.rfind(b"\n") + 1], source=path)
    except (OSError, ValueError, RecursionError) as exc:
        raise LauncherFileInvalid(path, f"cannot be read: {exc}") from exc
    for number, row in enumerate(rows, 1):
        if not _fits(row, rows[number - 2] if number > 1 else None):
            raise LauncherFileInvalid(path, f"cannot be used: record {number} is no history line, or not in its place")
    return rows


def _read_state(store: Path) -> _State:
    rows = _read_history(store)
    tree = read_tree(store) if _present(store / TREE) else None
    canary = read_canary(store)
    if not rows and (tree or canary):
        raise LauncherFileInvalid(store / HISTORY, "holds no line although a pointer file exists: the history was lost")
    written = [row["new_tree"] for row in rows
               if row["phase"] in FINISHED and row["action"] in ("install", "promote", "rollback")]
    if tree is None and written:
        raise LauncherFileInvalid(store / TREE, f"is missing although the history says that it holds {written[-1]!r}")
    return _State(rows, tree, canary)


def _snapshot(store: Path) -> _State:
    """The state without the lock: two equal readings in a row, so that no write went on between its files."""
    for _ in range(5):
        if (seen := _read_state(store)) == _read_state(store):
            return seen
    raise LauncherFileInvalid(store / HISTORY, "keeps changing while it is read")


def _staged(rows: List[Row]) -> Optional[Row]:
    """The last staging that was not promoted or cancelled."""
    ends = [row for row in rows if row["phase"] in FINISHED and row["action"] in ("stage", "promote", "cancel")]
    return ends[-1] if ends and ends[-1]["action"] == "stage" else None


def _promotions(store: Path, rows: List[Row]) -> List[Row]:
    found: List[Row] = []
    for row in (row for row in rows if row["phase"] in FINISHED):
        if row["action"] == "promote":
            found.append(row)
        elif row["action"] == "rollback" and (not found or found.pop()["staging_id"] != row["staging_id"]):
            raise LauncherFileInvalid(store / HISTORY, "rolls back a promotion that is not the last one")
    return found


def _verdict(store: Path, state: _State) -> str:
    """How the open intent ends by what its pointer says now: ``finished``, ``put_back``, or a refusal."""
    intent, canary = state.rows[-1], state.canary
    if intent["action"] in ("stage", "cancel"):
        path, staged = store / CANARY, _staged(state.rows)
        now = (canary.staging_id, canary.tree) if canary else None
        old = (staged and staged["staging_id"], intent["old_tree"]) if intent["old_tree"] else None
        new = (intent["staging_id"], intent["new_tree"]) if intent["new_tree"] else None
    else:
        path, now, old, new = store / TREE, state.tree, intent["old_tree"], intent["new_tree"]
    if now == new:  # first: a migration promotes the tree that already stands there
        if intent["action"] == "promote" and canary and canary.staging_id != intent["staging_id"]:
            raise LauncherStateError(f"{store / CANARY} holds {canary!r}, not the promoted {intent!r}: changed by hand")
        return "finished"
    if now == old:
        return "put_back"
    raise LauncherStateError(f"{path} was changed by hand: it holds {now!r}, neither the old value {old!r} nor the new "
                             f"value {new!r} of the open {intent['action']}")


def promotions(store: Path) -> List[Row]:
    """The finished promotions that still count, newest last. One that was rolled back does not count."""
    return _promotions(Path(store), _snapshot(Path(store)).rows)


def protected_trees(store: Path) -> Dict[str, List[str]]:
    """``{release: [reason]}`` for the releases that no cleanup may remove; empty before the first install.

    An open intent counts by the end that the next write will give it. Raises ``LauncherStateError`` when a file
    cannot be used, a malformed canary included: the caller then removes nothing.
    """
    state = _snapshot(store := Path(store))
    rows = state.rows
    if rows and rows[-1]["phase"] == "intent":
        rows = [*rows, {**rows[-1], "phase": _verdict(store, state)}]
    found = {state.tree: ["named in launcher-tree"]} if state.tree else {}
    if state.canary:
        found.setdefault(state.canary.tree, []).append("named in launcher-canary")
    for row in _promotions(store, rows)[-KEPT_PROMOTIONS:]:
        found.setdefault(row["new_tree"], []).append(f"launcher promotion {row['staging_id']}")
    return found


class Held:
    """The lock of one store, made by ``locked`` and good only inside its ``with`` block and in its own process."""

    def __init__(self, store: Path):
        self.store, self.pid = store, os.getpid()


@contextlib.contextmanager
def locked(store: Path, *, timeout: float = 10.0) -> Iterator[Held]:
    """The one writer of this store; ``LauncherLocked`` when another one still holds it after ``timeout`` seconds."""
    path, limit, held = Path(store) / LOCK, time.monotonic() + timeout, None
    path.parent.mkdir(exist_ok=True)
    with path.open("ab") as handle:
        while held is None:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held = Held(Path(store))
            except BlockingIOError:
                if time.monotonic() >= limit:
                    raise LauncherLocked(f"{path} is still held by another process after {timeout} s") from None
                time.sleep(0.02)
        try:
            yield held
        finally:
            held.pid = 0
            fcntl.flock(handle, fcntl.LOCK_UN)


def _sync_folder(folder: Path) -> None:
    descriptor = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def append_line(store: Path, path: Path, row: Mapping[str, object]) -> None:
    """One line on disk, or ``OSError``. A torn last line is sealed first, so that this one stands on its own."""
    if _present(path):
        rewrite_locked(path, lambda data: data if data.endswith(b"\n") or not data else data + TORN_TAIL_CLOSED + b"\n")
    append_locked(path, dict(row))
    for folder in (path.parent, store):  # the first line can be in a new folder
        _sync_folder(folder)


def _append(store: Path, phase: str, action: Row) -> Row:
    at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    row = {**dict.fromkeys(_FIELDS), **action, "at": at, "phase": phase}
    append_line(store, store / HISTORY, row)
    return row


def _point(path: Path, content: Optional[str]) -> None:
    """Replace a pointer file, or remove it with None; on disk before the next step."""
    if content is None:
        path.unlink(missing_ok=True)
    else:
        atomic_write_text(path, content)
    _sync_folder(path.parent)


def _plan(store: Path, action: str, state: _State, arguments: Row) -> Tuple[Optional[str], ...]:
    """``(kind, staging_id, old_tree, new_tree)`` of the intent, or the refusal of an action that has no start."""
    canary, staged = state.canary, _staged(state.rows)
    if action == "install":
        return None, None, state.tree, arguments["tree"]
    if state.tree is None:
        raise LauncherStateError(f"{action} needs a launcher-tree, and {store / TREE} is missing: install first")
    if action == "rollback":
        found = _promotions(store, state.rows)
        if len(found) < 2:
            raise LauncherStateError("rollback needs a promotion before the last one, and the history holds none")
        return found[-1]["kind"], found[-1]["staging_id"], state.tree, found[-2]["new_tree"]
    known = staged and (staged["staging_id"], staged["new_tree"], staged["kind"])
    if canary and (shown := (canary.staging_id, canary.tree, canary.kind)) != known:
        raise LauncherStateError(f"{store / CANARY} holds {shown!r} and the history says {known!r}: changed by hand")
    if action == "stage":
        return arguments["kind"], secrets.token_hex(8), canary and canary.tree, arguments["tree"]
    if canary is None:
        raise LauncherStateError(f"{action} needs a canary, and {store / CANARY} is missing")
    promote = action == "promote"
    return canary.kind, canary.staging_id, state.tree if promote else canary.tree, canary.tree if promote else None


def preview(store: Path) -> Tuple[_State, Optional[Row]]:
    """What ``close_intent`` would return, read without the lock and without a write."""
    state = _snapshot(store := Path(store))
    if not state.rows or state.rows[-1]["phase"] != "intent":
        return state, None
    closed = {**state.rows[-1], "phase": _verdict(store, state)}
    canary = None if (closed["action"], closed["phase"]) == ("promote", "finished") else state.canary
    return _State([*state.rows, closed], state.tree, canary), closed


def close_intent(held: Held) -> Tuple[_State, Optional[Row]]:
    """Close the write that stopped after its intent; the state after that, and the closing line or None."""
    if not isinstance(held, Held) or held.pid != os.getpid():
        raise LauncherLocked("a write needs the lock: call it inside `with locked(store) as held`")
    store, state = held.store, _read_state(held.store)
    if not state.rows or state.rows[-1]["phase"] != "intent":
        return state, None
    phase = _verdict(store, state)
    if phase == "finished" and state.rows[-1]["action"] == "promote":
        _point(store / CANARY, None)
    closed = _append(store, phase, state.rows[-1])
    return _read_state(store), closed


def write(held: Held, action: str, **arguments: str) -> Row:
    """Do ``action`` in the order of ADR-111 decision 3 and return its ``done`` line.

    Whether the action is allowed (the evidence of the canary, the rule for ``--replace-canary``) is for the caller;
    this function guards the lock, the order and the values. ``ARGUMENTS`` names what each action takes. A rollback
    line carries the ``kind`` and ``staging_id`` of the promotion that it undoes. ``LauncherStateError`` is a refusal;
    after an ``OSError`` the next call closes what stopped here.
    """
    if action not in ARGUMENTS or set(arguments) != ARGUMENTS[action]:
        raise LauncherStateError(f"{action!r} with {sorted(arguments)}: known are {ARGUMENTS}")
    for name, value in arguments.items():
        if not _text(value) or (name == "kind" and value not in KINDS):
            raise LauncherStateError(f"{action}: {value!r} is not a valid {name}")
    state, _closed = close_intent(held)
    store = held.store
    kind, staging_id, old, new = _plan(store, action, state, arguments)
    pointer = store / (CANARY if action in ("stage", "cancel") else TREE)
    if new is not None:
        _check_release(store, new, pointer)
    row = _append(store, "intent", dict(zip(_FIELDS[2:], (action, kind, staging_id, old, new))))
    content = None if new is None else f"{new}\n"
    if action == "stage":
        canary = Canary(staging_id, new, row["at"], arguments["project_id"], arguments["script"], kind)
        content = "".join(f"{name}={value}\n" for name, value in canary._asdict().items())
    _point(pointer, content)
    if action == "promote":
        _point(store / CANARY, None)
    return _append(store, "done", row)
