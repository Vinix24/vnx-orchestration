"""``vnx guard role add|remove|list``: keeps ``$HOME/.vnx/compaction-roles.tsv``, the list that ``role_compaction`` reads.

A refusal is one line on stderr and exit 1, and the list stays as it is. A change writes its ledger line first (ADR-005)."""
import json
import os
import sys
import time
from argparse import Namespace
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional, Tuple, Union

import action_ledger_write as writer
import hook_coverage
import role_compaction as rules
from append_receipt_internals.idempotency import _flock_until
from atomic_io import atomic_write_text

BRIEFS = ("daily-log/handoff.md", "handoff.md")
READ_CHARACTERS = 3 * 25_000  # one Read holds 25,000 tokens, and a token is about 3 characters at the least


class Refused(Exception):
    """Why nothing changed, in one line."""


def _read(path: Path) -> Tuple[List[bytes], list]:
    """The raw lines with their ends, and the rows of ``role_compaction``, whose numbers count the raw lines from 1."""
    try:
        raw = writer._load(path).splitlines(keepends=True)
    except OSError as exc:
        raise Refused(f"the list is not a regular file that this user can read: {type(exc).__name__}") from exc
    return raw, rules._rows(b"\n".join(line.rstrip(b"\r\n") for line in raw).decode("utf-8", "surrogateescape"))


def _measure(brief: str) -> Tuple[Union[int, str], str]:
    """Characters and time of the last change; ``missing`` or ``unreadable`` in the place of the number."""
    try:
        with open(brief, "rb") as handle:
            changed = datetime.fromtimestamp(os.fstat(handle.fileno()).st_mtime, timezone.utc)
            return len(handle.read().decode("utf-8", "replace")), changed.isoformat(timespec="seconds")
    except OSError as exc:
        return "missing" if isinstance(exc, FileNotFoundError) else "unreadable", "-"


def _change(path: Path, name: str, folder: str = "", brief: str = "") -> None:
    """Adds the line, or without a folder takes the name out. One lock holds the read, the check, the ledger line and the write."""
    state = path.with_name("role-compaction")
    try:
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        with open(state / ".lock", "a", encoding="utf-8") as lock:
            if not _flock_until(lock.fileno(), time.monotonic() + rules.LOCK_SECONDS):
                raise TimeoutError
            raw, rows = _read(path)
            hits = [at for at, fields, _ in rows if fields[0] == name and (folder or len(fields) > 1)
                    or folder and fields[1:2] in ([folder], [folder + "/"])]
            if bool(hits) == bool(folder):
                raise Refused(f"this name or folder is already listed, on line {hits[0]}" if folder else "this name is not listed")
            data = b"".join(line for at, line in enumerate(raw, 1) if folder or at not in hits)
            if folder:
                data += b"\n" * (data[-1:] not in (b"", b"\n", b"\r")) + f"{name}\t{folder}\t{brief}\n".encode()
            now, event = datetime.now(timezone.utc).isoformat(timespec="seconds"), "role_added" if folder else "role_removed"
            torn = writer._load(state / "receipts.ndjson")[-1:] not in (b"", b"\n")
            writer._append(state / "receipts.ndjson", b"\n" * torn + json.dumps({"time": now, "name": name, "event": event}).encode() + b"\n")
            path.exists() and path.chmod(0o600)  # the atomic write keeps the mode of the file it replaces
            atomic_write_text(path, data.decode("latin-1"), "latin-1")  # latin-1 gives back every byte as it was
    except (OSError, ValueError) as exc:
        raise Refused(f"the list did not change: {type(exc).__name__}") from exc


def _add(path: Path, name: str, typed: str, brief: Optional[str]) -> None:
    folder = os.path.realpath(typed) if typed else ""  # an empty word is not the current folder
    found = brief if brief is not None else next((b for b in BRIEFS if os.path.isfile(os.path.join(folder, b))), None)
    role = rules._role([name, folder, BRIEFS[-1] if found is None else found])
    for wrong, why in ((isinstance(role, str), f"the line would not count: {role}"),
                       (hook_coverage._under_worktree(folder), "the folder is in a VNX worktree, where the guard is silent"),
                       (hook_coverage.session_project_root(folder, {}), "the folder is in a project with a T0, whose own rules win"),
                       (found is None, f"the folder has no {' and no '.join(BRIEFS)}: name the brief with --brief")):
        if wrong:
            raise Refused(why)
    _change(path, name, folder, found)
    print(f"Added {name}: folder {folder}, brief {found}." + f" The folder was typed as {typed!r}." * (folder != typed))
    size = _measure(role.brief)[0]
    if size in ("missing", 0):
        print("The brief does not exist yet or is empty: the first held compaction asks for it.")
    elif size == "unreadable" or size > READ_CHARACTERS:
        print(f"One Read may not hold the brief. Its characters: {size}, the limit: {READ_CHARACTERS}.")
    print("Only a change with the Edit or Write tool counts as bringing the brief up to date; a change from a shell does not.")


def _show(path: Path) -> int:
    rows = _read(path)[1]
    for at, fields, role in rows:
        cells = [*fields[:3], "-", "-"][:3] if len(fields) > 1 and fields[0].strip() else [f"line {at}", "-", "-"]
        cells += ["-", "-", role] if isinstance(role, str) else [*_measure(role.brief), "ok"]
        print("\t".join(text if text.isprintable() else ascii(text) for text in map(str, cells)))
    if not rows:
        print("There is no list, or it has no lines: no folder without a T0 is guarded.")
    return int(any(isinstance(role, str) for _, _, role in rows))


def run(args: Namespace, home: Path) -> int:
    path = home / ".vnx" / "compaction-roles.tsv"
    try:
        if args.role_command == "list":
            return _show(path)
        _add(path, args.name, args.folder, args.brief) if args.role_command == "add" else _change(path, args.name)
    except Refused as exc:
        print(f"vnx guard role: {exc}", file=sys.stderr)
        return 1
    return 0
