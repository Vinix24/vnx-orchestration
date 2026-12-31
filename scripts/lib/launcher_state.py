"""The launcher pointers, their history and the repair of a write that stopped halfway (ADR-111 decisions 2 and 3).

``bin/launcher-tree`` and ``bin/launcher-canary`` pick the release that supplies the launcher of every launchd job;
the stub ``scripts/launchd/vnx_pinned_launcher_stub.sh`` reads them. This is the one module that writes them. Every
function takes the store root (``~/.vnx-system`` in production) and none has a default for it.
"""
from __future__ import annotations

import contextlib
import fcntl
import os
import re
import secrets
import stat
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterator, List, NamedTuple, Optional, Tuple

from atomic_io import atomic_write_text
from ndjson_io import TORN_TAIL_CLOSED, read_ndjson_strict_bytes
from state_writer import append_locked, rewrite_locked

TREE, CANARY, LOCK = "bin/launcher-tree", "bin/launcher-canary", "bin/.launcher.lock"
HISTORY = "state/launcher-history.ndjson"
LAUNCHER = "scripts/launchd/vnx_pinned_launcher.sh"
KINDS, KEPT_PROMOTIONS = ("release", "migration"), 3
ARGUMENTS = {"install": {"tree"}, "stage": {"tree", "kind", "project_id", "script"},
             "promote": set(), "cancel": set(), "rollback": set()}
FINISHED = ("done", "finished")  # the two ends that say the pointer was written
_FIELDS = ("at", "phase", "action", "kind", "staging_id", "old_tree", "new_tree")
Row = Dict[str, Optional[str]]


class LauncherStateError(Exception):
    """The base of every refusal of this module."""


class LauncherFileInvalid(LauncherStateError):
    """A pointer file or the history cannot be used; ``path`` names the file and ``reason`` says why."""

    def __init__(self, path: Path, reason: str):
        super().__init__(f"{path} {reason}")
        self.path, self.reason = path, reason


class LauncherRefused(LauncherStateError):
    """The action cannot be done from the present state, or its arguments are wrong."""


class LauncherLocked(LauncherStateError):
    """The lock is held by another process, or the caller of a write does not hold it."""


class Canary(NamedTuple):
    staging_id: str
    tree: str
    staged_at: str
    project_id: str
    script: str
    kind: str


class _State(NamedTuple):
    rows: List[Row]
    tree: Optional[str]
    canary: Optional[Canary]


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
            raise LauncherFileInvalid(path, "is not a file")
        lines = path.read_bytes().decode("utf-8").split("\n")
    except FileNotFoundError as exc:
        raise LauncherFileInvalid(path, "is missing") from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise LauncherFileInvalid(path, f"cannot be read: {exc}") from exc
    return lines if lines[-1] else lines[:-1]


def _control(text: str) -> bool:
    return any(ord(char) < 32 or 127 <= ord(char) < 160 for char in text)


def _check_release(store: Path, name: str, source: Path) -> None:
    """``check_tree`` of the stub, and the exact folder name: a disk that ignores case would let ``V1`` through."""
    if name in ("", ".") or ".." in name or "/" in name or _control(name):
        raise LauncherFileInvalid(source, f"names {name!r}, which is not a release name")
    versions = store / "versions"
    try:
        release = (versions / name).resolve(strict=True)
        if release.parent != versions.resolve(strict=True) or name not in os.listdir(versions):
            raise LauncherFileInvalid(source, f"names {name!r}, which is not a release directly under {versions}")
        if not stat.S_ISREG(os.stat(release / LAUNCHER).st_mode):
            raise FileNotFoundError(LAUNCHER)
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
        if not equals or name not in Canary._fields or name in found:
            raise LauncherFileInvalid(path, f"holds an unknown or repeated line: {line!r}")
        if not value or value[0].isspace() or _control(value) or (name == "kind" and value not in KINDS):
            raise LauncherFileInvalid(path, f"holds an invalid value: {line!r}")
        found[name] = value
    if len(found) != len(Canary._fields):
        raise LauncherFileInvalid(path, f"misses {', '.join(sorted(set(Canary._fields) - set(found)))}")
    canary = Canary(**found)
    _check_release(Path(store), canary.tree, path)
    return canary


def _text(value: object) -> bool:
    return isinstance(value, str) and value != ""


def _row_fault(row: object, before: Optional[Row]) -> Optional[str]:
    """Why ``row`` cannot follow ``before`` in the history, or None when it can."""
    if not isinstance(row, dict) or set(row) != set(_FIELDS):
        return "does not hold exactly the fields of a history line"
    action, staged = row["action"], (row["kind"], row["staging_id"])
    if row["phase"] not in ("intent", "put_back", *FINISHED) or action not in tuple(ARGUMENTS) or not _text(row["at"]):
        return "has an unknown phase, action or time"
    if staged != (None, None) if action == "install" else not (staged[0] in KINDS and _text(staged[1])):
        return "has a kind or staging_id that does not fit its action"
    old_fits = _text(row["old_tree"]) or (row["old_tree"] is None and action in ("install", "stage"))
    if not old_fits or (row["new_tree"] is not None if action == "cancel" else not _text(row["new_tree"])):
        return "has an old_tree or new_tree that does not fit its action"
    is_open = before is not None and before["phase"] == "intent"
    if row["phase"] == "intent":
        return "opens an intent while the one before it has no end" if is_open else None
    same = is_open and all(row[name] == before[name] for name in _FIELDS[2:])
    return None if same else "ends an action that is not the one of the line before it"


def _read_history(store: Path) -> List[Row]:
    """Every complete line. A last line without its newline was not written; any other bad line refuses them all."""
    path, rows = store / HISTORY, []
    if not _present(path):
        return rows
    try:
        data = path.read_bytes()
        found = read_ndjson_strict_bytes(data[:data.rfind(b"\n") + 1], source=path)
    except (OSError, ValueError, RecursionError) as exc:
        raise LauncherFileInvalid(path, f"cannot be read: {exc}") from exc
    for number, row in enumerate(found, 1):
        if fault := _row_fault(row, rows[-1] if rows else None):
            raise LauncherFileInvalid(path, f"cannot be used: record {number} {fault}")
        rows.append(row)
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
    seen = _read_state(store)
    for _ in range(5):
        before, seen = seen, _read_state(store)
        if seen == before:
            return seen
    raise LauncherFileInvalid(store / HISTORY, "keeps changing while it is read")


def _staged(rows: List[Row]) -> Optional[Row]:
    """The last staging that was not promoted or cancelled."""
    last = None
    for row in (row for row in rows if row["phase"] in FINISHED):
        if row["action"] in ("stage", "promote", "cancel"):
            last = row if row["action"] == "stage" else None
    return last


def _promotions(store: Path, rows: List[Row]) -> List[Row]:
    found: List[Row] = []
    for row in (row for row in rows if row["phase"] in FINISHED):
        if row["action"] == "promote":
            found.append(row)
        elif row["action"] == "rollback":
            if not found or found.pop()["staging_id"] != row["staging_id"]:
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
            raise LauncherRefused(f"{store / CANARY} holds staging {canary.staging_id!r}, not the promoted "
                                  f"{intent['staging_id']!r}: it was changed by hand")
        return "finished"
    if now == old:
        return "put_back"
    raise LauncherRefused(f"{path} holds {now!r}, neither the old value {old!r} nor the new value {new!r} of the "
                          f"open {intent['action']}: it was changed by hand")


def promotions(store: Path) -> List[Row]:
    """The finished promotions that still count, newest last. One that was rolled back does not count."""
    return _promotions(Path(store), _snapshot(Path(store)).rows)


def protected_trees(store: Path) -> Dict[str, List[str]]:
    """``{release: [reason]}`` for the releases that no cleanup may remove; empty before the first install.

    An open intent counts by the end that the next write will give it. Raises ``LauncherStateError`` when a file
    cannot be used, a malformed canary included: the caller then removes nothing.
    """
    store = Path(store)
    state, found = _snapshot(store), {}
    rows = state.rows
    if rows and rows[-1]["phase"] == "intent":
        rows = [*rows, {**rows[-1], "phase": _verdict(store, state)}]
    if state.tree:
        found.setdefault(state.tree, []).append("named in launcher-tree")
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
    """The one writer of this store. ``LauncherLocked`` when another process still holds it after ``timeout`` seconds."""
    path, limit = Path(store) / LOCK, time.monotonic() + timeout
    path.parent.mkdir(exist_ok=True)
    with path.open("ab") as handle:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= limit:
                    raise LauncherLocked(f"{path} is still held by another process after {timeout} s") from None
                time.sleep(0.02)
        held = Held(Path(store))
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


def _append(store: Path, row: Row) -> None:
    """One line on disk, or ``OSError``. A torn last line is sealed first, so that this one stands on its own."""
    path = store / HISTORY
    if _present(path):
        rewrite_locked(path, lambda data: data if data.endswith(b"\n") or not data else data + TORN_TAIL_CLOSED + b"\n")
    append_locked(path, row)
    _sync_folder(path.parent)
    _sync_folder(store)  # the first line can be in a new folder


def _put(path: Path, content: str) -> None:
    atomic_write_text(path, content)
    _sync_folder(path.parent)


def _remove(path: Path) -> None:
    path.unlink(missing_ok=True)
    _sync_folder(path.parent)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _close_open_intent(store: Path) -> _State:
    state = _read_state(store)
    if not state.rows or state.rows[-1]["phase"] != "intent":
        return state
    intent, phase = state.rows[-1], _verdict(store, state)
    if phase == "finished" and intent["action"] == "promote":
        _remove(store / CANARY)
    _append(store, {**intent, "at": _now(), "phase": phase})
    return _read_state(store)


def _plan(store: Path, action: str, state: _State, tree: Optional[str], kind: Optional[str]
          ) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
    """``(kind, staging_id, old_tree, new_tree)`` of the intent, or the refusal of an action that has no start."""
    canary, staged = state.canary, _staged(state.rows)
    if action == "install":
        return None, None, state.tree, tree
    if state.tree is None:
        raise LauncherRefused(f"{action} needs a launcher-tree, and {store / TREE} is missing: install first")
    if action == "rollback":
        found = _promotions(store, state.rows)
        if len(found) < 2:
            raise LauncherRefused("rollback needs a promotion before the last one, and the history holds none")
        return found[-1]["kind"], found[-1]["staging_id"], state.tree, found[-2]["new_tree"]
    if canary:
        known = (staged["staging_id"], staged["new_tree"], staged["kind"]) if staged else None
        if (shown := (canary.staging_id, canary.tree, canary.kind)) != known:
            raise LauncherRefused(f"{store / CANARY} holds {shown!r} and the history says {known!r}: changed by hand")
    if action == "stage":
        return kind, secrets.token_hex(8), canary.tree if canary else None, tree
    if canary is None:
        raise LauncherRefused(f"{action} needs a canary, and {store / CANARY} is missing")
    promote = action == "promote"
    return canary.kind, canary.staging_id, state.tree if promote else canary.tree, canary.tree if promote else None


def write(held: Held, action: str, **arguments: str) -> Row:
    """Do ``action`` in the order of ADR-111 decision 3 and return its ``done`` line.

    Whether the action is allowed (the evidence of the canary, the rule for ``--replace-canary``) is for the caller;
    this function guards the lock, the order and the values. An open intent is closed first. ``install`` takes
    ``tree``; ``stage`` takes ``tree``, ``kind``, ``project_id`` and ``script``; the others take nothing. A rollback
    line carries the ``kind`` and ``staging_id`` of the promotion that it undoes. Raises ``LauncherStateError`` for a
    refusal, and ``OSError`` when a file cannot be written: the next call then closes what stopped here.
    """
    if not isinstance(held, Held) or held.pid != os.getpid():
        raise LauncherLocked("a write needs the lock: call it inside `with locked(store) as held`")
    if action not in ARGUMENTS or set(arguments) != ARGUMENTS[action]:
        raise LauncherRefused(f"{action!r} with {sorted(arguments)}: known are {ARGUMENTS}")
    for name, value in arguments.items():
        if not _text(value) or value[0].isspace() or not value.isprintable() or (name == "kind" and value not in KINDS):
            raise LauncherRefused(f"{action}: {value!r} is not a valid {name}")
    store = held.store
    state = _close_open_intent(store)
    kind, staging_id, old, new = _plan(store, action, state, arguments.get("tree"), arguments.get("kind"))
    pointer = store / (CANARY if action in ("stage", "cancel") else TREE)
    if new is not None:
        _check_release(store, new, pointer)
    row: Row = dict(zip(_FIELDS, (_now(), "intent", action, kind, staging_id, old, new)))
    _append(store, row)
    if action == "stage":
        canary = Canary(staging_id, new, row["at"], arguments["project_id"], arguments["script"], kind)
        _put(pointer, "".join(f"{name}={value}\n" for name, value in canary._asdict().items()))
    elif action != "cancel":
        _put(pointer, f"{new}\n")
    if action in ("promote", "cancel"):
        _remove(store / CANARY)
    end = {**row, "at": _now(), "phase": "done"}
    _append(store, end)
    return end
