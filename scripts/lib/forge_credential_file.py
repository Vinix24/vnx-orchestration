#!/usr/bin/env python3
"""The Linux source of the gate App credentials: two protected files (ADR-110)."""

from __future__ import annotations

import os
import pwd
import shlex
import stat
from pathlib import Path

RUNBOOK = "docs/operations/FORGE_GATE.md"


class CredentialFileError(RuntimeError):
    """A credential file is absent or unsafe. The message never holds file content."""


def credential_path(name: str) -> Path:
    """``<home>/.config/vnx/gate-app/<name>``, home from the password database, never ``$HOME``."""
    try:
        home = pwd.getpwuid(os.geteuid()).pw_dir
    except KeyError:
        home = ""
    if not os.path.isabs(home):
        raise CredentialFileError(
            f"no absolute home directory for uid {os.geteuid()} in the password database. "
            f"Repair the account entry (see: getent passwd {os.geteuid()}). Runbook: {RUNBOOK}")
    return Path(home) / ".config" / "vnx" / "gate-app" / name


def refusal(path: Path, problem: str, repair: str = "") -> CredentialFileError:
    """A refusal; ``repair`` defaults to installing the file again."""
    q, parent = shlex.quote(str(path)), shlex.quote(str(path.parent))
    repair = repair or f"mkdir -p -m 700 {parent} && install -m 600 <your-copy> {q}"
    return CredentialFileError(f"{path} {problem}. Repair: {repair} (runbook: {RUNBOOK})")


def _open_checked(path: Path, *, directory: bool, dir_fd: int | None = None) -> int:
    """Open without following a link, then judge the opened descriptor, not the path."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    # O_NONBLOCK: opening a FIFO must return so the type check can refuse it.
    flags |= os.O_DIRECTORY if directory else os.O_NONBLOCK
    target = str(path) if dir_fd is None else path.name
    q = shlex.quote(str(path))
    try:
        fd = os.open(target, flags, dir_fd=dir_fd)
    except FileNotFoundError:
        raise refusal(path, "is missing", f"mkdir -m 700 {q}" if directory else "") from None
    except OSError as exc:
        if os.path.islink(path):
            remake = f"rm {q} && mkdir -m 700 {q}" if directory else (
                f"rm {q} && install -m 600 <your-copy> {q}")
            raise refusal(path, "is a symlink", remake) from None
        raise refusal(path, f"cannot be opened ({exc.strerror})", f"ls -ld {q}") from None
    info = os.fstat(fd)
    mode = stat.S_IMODE(info.st_mode)
    problem = repair = ""
    if not directory and not stat.S_ISREG(info.st_mode):
        problem, repair = "is not a regular file", f"mv {q} {q}.old && install -m 600 <your-copy> {q}"
    elif info.st_uid != os.geteuid():
        problem, repair = "is not owned by the effective user", f'sudo chown "$(id -un)" {q}'
    elif mode & (0o066 if directory else 0o077):
        problem = f"has mode {mode:04o}, open to group or other"
        repair = f"chmod {700 if directory else 600} {q}"
    if problem:
        os.close(fd)
        raise refusal(path, problem, repair)
    return fd


def read_credential(name: str) -> str:
    """The stripped, non-empty content of credential ``name``, or raise."""
    path = credential_path(name)
    dir_fd = _open_checked(path.parent, directory=True)
    try:
        fd = _open_checked(path, directory=False, dir_fd=dir_fd)
    finally:
        os.close(dir_fd)
    try:
        with os.fdopen(fd, "rb") as handle:
            value = handle.read().decode("utf-8").strip()
    except UnicodeDecodeError:
        raise refusal(path, "is not UTF-8 text") from None
    except OSError as exc:
        raise refusal(path, f"cannot be read ({exc.strerror})", f"ls -l {shlex.quote(str(path))}") from None
    if not value:
        raise refusal(path, "is empty")
    return value
