"""What an item of a standing grant may be: its programs and its paths (ADR-116, decisions 2 and 8).
Both checks answer with a code, or ``None`` when nothing is refused. They raise nothing and never repeat a path."""
from __future__ import annotations

import errno
import os
import re
import stat
import time
from pathlib import Path
from types import MappingProxyType
from typing import Iterator, Mapping, Optional, Sequence

import content_class
import review_read_deny

INPUT_INVALID, PROGRAM_NOT_ALLOWED = "input_invalid", "program_not_allowed"
RESTRICTED_PATH, BOUNDARY_UNREADABLE = "restricted_path", "boundary_unreadable"

# Program -> the exit codes that count as measured. ``grep`` ends with 1 when no line matched.
READ_ONLY_PROGRAMS: Mapping[str, frozenset[int]] = MappingProxyType({
    **dict.fromkeys(("ls", "stat", "wc", "du", "df"), frozenset({0})), "grep": frozenset({0, 1})})
# These read the current folder when no path is named, so their paths stand after ``--``: at least this many arguments.
_AFTER_DASHES = {"ls": 1, "du": 1, "grep": 2}
_FIELDS = {"next_plan_task": {"id"}, "read_only_measurement": {"id", "argv", "times", "timeout_s"}}
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")  # never an option: the id becomes an argument of ``vnx dispatch``


def _argv_refusal(argv: object) -> Optional[str]:
    if type(argv) is not list or not argv or not all(isinstance(arg, str) and "\0" not in arg for arg in argv):
        return INPUT_INVALID
    program, *args = argv
    if program not in READ_ONLY_PROGRAMS:
        return PROGRAM_NOT_ALLOWED
    named = args[args.index("--") + 1:] if "--" in args else []
    short = len(named) < _AFTER_DASHES.get(program, 0)
    unnamed = short or program in _AFTER_DASHES and any(arg.startswith("-") for arg in named)
    return INPUT_INVALID if unnamed or any(arg.startswith("--files0-from") for arg in args) else None


def items_refusal(action: object, items: object) -> Optional[str]:
    """``input_invalid``, ``program_not_allowed`` or ``None`` for the items of one proposal."""
    fields, seen = _FIELDS.get(action) if isinstance(action, str) else None, set()
    if fields is None or not isinstance(items, (list, tuple)) or not items:
        return INPUT_INVALID
    for item in items:
        if not isinstance(item, Mapping) or set(item) != fields or not isinstance(name := item["id"], str) or (
                not _ID.fullmatch(name) or name in seen):
            return INPUT_INVALID
        seen.add(name)
        if "argv" in fields:
            in_range = all(type(item[key]) is int and item[key] >= 1 for key in ("times", "timeout_s"))
            code = _argv_refusal(item["argv"]) if in_range and item["timeout_s"] <= 600 else INPUT_INVALID
            if code is not None:
                return code
    return None


def _forms(arg: str) -> Iterator[str]:
    """The argument, what follows ``=``, and what can follow a short option, also in a cluster (``-rfPATH``)."""
    yield from (arg, arg.partition("=")[2])
    if arg.startswith("-") and not arg.startswith("--"):
        yield from (arg[start:] for start in range(2, len(arg)))


def _target(path: str) -> Optional[str]:
    """The real path of what is there, ``None`` when nothing is. What cannot be read raises."""
    try:
        return os.path.realpath(path, strict=True)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):  # ELOOP: links that only name each other
            return None
        raise


def _path_is_free(path: str, boundary: content_class.Boundary) -> bool:
    """True only for a class that is known to be free, with no restricted root below the path."""
    origin = content_class.classify_path(path, boundary, quiet=True)
    known = origin.cls in (content_class.OWN, content_class.FABRIC) or (
        (origin.cls, origin.source) == (content_class.UNKNOWN, content_class.SRC_NONE))
    return known and not any(review_read_deny._within(root, Path(path))
                             for root in (*boundary.client_roots, *boundary.personal_roots))


def _enter(path: str, boundary: content_class.Boundary, todo: list[str]) -> bool:
    """False when ``path`` leads to a restricted place; a folder goes on the list of the walk."""
    if not _path_is_free((target := _target(path)) or os.path.realpath(path), boundary):
        return False
    if target is not None and stat.S_ISDIR(os.stat(target).st_mode):  # ``os.path.isdir`` hides an error
        todo.append(target)
    return True


def _walk_is_free(todo: list[str], boundary: content_class.Boundary, deadline: float) -> bool:
    """Every folder on the list and below it, each real one once, also behind a link. What cannot be read raises."""
    seen = set()
    while todo:
        if (key := ((there := os.stat(folder := todo.pop())).st_dev, there.st_ino)) in seen:
            continue
        seen.add(key)
        with os.scandir(folder) as entries:
            for entry in entries:
                if not time.monotonic() < deadline or (  # in this form a NaN refuses
                        entry.name == content_class.PROJECT_MARKER and not _path_is_free(folder, boundary)):
                    return False
                if entry.is_dir(follow_symlinks=False):
                    todo.append(entry.path)
                elif entry.is_symlink() and _target(entry.path) is not None and not _enter(entry.path, boundary, todo):
                    return False
    return time.monotonic() < deadline


def _args_are_free(root: Path, args: Sequence[str], boundary: content_class.Boundary, limit: float) -> bool:
    deadline, todo = time.monotonic() + limit, []
    for form in filter(None, dict.fromkeys(form for arg in args for form in _forms(arg))):
        if content_class.classify_text(form, boundary) or not _enter(os.path.join(root, form), boundary, todo):
            return False
    return not todo or _walk_is_free(todo, boundary, deadline)


def path_refusal(root: Path, scope_ref: str, items: Sequence[Mapping], *, timeout_s: float) -> Optional[str]:
    """``restricted_path``, ``boundary_unreadable`` or ``None``; any exception is a refusal. The walk below the
    folders of one item stops at ``timeout_s`` or at the limit of that item, whichever is less."""
    code = BOUNDARY_UNREADABLE
    try:
        data, client, personal = review_read_deny.checked_boundary()
        boundary = content_class.load_boundary()
        if data is None or boundary.configured is not True or boundary.file_state != "good" or (
                (boundary.client_roots, boundary.personal_roots) != (client, personal)):  # changed between the reads
            return code
        code = RESTRICTED_PATH
        if not scope_ref or not _args_are_free(root, [scope_ref], boundary, timeout_s):
            return code
        for item in items:
            argv = [""] if set(item) == {"id"} else item["argv"]
            limit = min(timeout_s, item.get("timeout_s", timeout_s))
            if type(argv) is not list or not _args_are_free(root, argv[1:], boundary, limit):
                return code
    except Exception:
        return code
    return None
