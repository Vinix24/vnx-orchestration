"""The boundary of a codex builder, proven before each start (ADR-100, amendment 2026-12-27).

Nothing starts a builder with this yet: the door refuses codex (ADR-100 decision 4). The review denies what
may not be read; a builder gets a list of what may be, and everything else is closed.
"""
from __future__ import annotations

import contextlib
import json
import os
import socket
import subprocess
import tempfile
from pathlib import Path
from typing import Iterator, Mapping, Sequence

from codex_review_argv import _closed_args, closed_review_argv
from review_read_deny import ReadDenyUnavailable, _within

REASON = "builder_boundary_unproven"
_PROFILE = "vnx-builder"
_HOMEBREW = tuple(f"/opt/homebrew/{name}" for name in (
    "bin", "Cellar", "opt", "lib", "share/git-core", "etc/gitconfig", "etc/openssl@3"))  # not etc or var as a whole
_FLAGS = {"-c", "--disable", "--model"}  # each takes a value; ``--sandbox`` would switch the profile off
_HOST_NAMES = ("HOME", "USER", "LOGNAME", "TERM", "LANG", "PATH", "TMPDIR", "CODEX_HOME")
_LANE_NAMES = ("VNX_PROJECT_ID", "VNX_CURRENT_DISPATCH_ID", "VNX_WORKER_DISPATCH_ID", "VNX_WORKER_ROLE",
               "VNX_DISPATCH_PATHS", "VNX_DISPATCH_TMPDIR", "VNX_REPORT_PATH", "VNX_DATA_DIR",
               "VNX_DATA_DIR_EXPLICIT", "VNX_STATE_DIR", "VNX_PERMISSION_POLICY_DIGEST")
_CHECK_TIMEOUT = 10
# One bit per action that works. Only builtins after ls: a program the profile does not let start would look like a
# refusal. ``true`` with a redirection opens the target and writes nothing. 160 to 191 is no exit code of codex or a signal.
_CHECK = ('n=160; /bin/ls "$1/" && n=$((n|1)); read -r _ <"$2" && n=$((n|2)); true >>"$3" && n=$((n|4)); '
          'true >>"$4" && n=$((n|8)); true <>"$5" && n=$((n|16)); exit $n')
_ONLY_LISTS, _ALL_WORK = 161, 191
_OPEN = {2: "a file outside the checkout can be read", 4: "a write beside the checkout is possible",
         8: "a write under .git is possible", 16: "a local port can be reached"}


class BuilderBoundaryUnproven(RuntimeError):
    """The builder may not start. Names the kind of problem, never a path."""
    def __init__(self, kind: str) -> None:
        super().__init__(f"{REASON}: {kind}")


def builder_env(lane: Mapping[str, str], host: Mapping[str, str]) -> dict[str, str]:
    """The whole environment of the child: fixed names, so a name nobody thought of stays out. ``lane`` wins over
    ``host``, and a ``VNX_`` name comes from ``lane`` only: the one in ``host`` may belong to another dispatch."""
    found = {name: lane.get(name, host.get(name)) for name in _HOST_NAMES} | {name: lane.get(name) for name in _LANE_NAMES}
    return {name: value for name, value in found.items() if value is not None}


def _row_path(path: Path, *, folder: bool) -> str:
    """The real path of a row. A link is refused, because its target would open; so is a folder that holds the home."""
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts or path.is_symlink() or not (path.is_dir() if folder else path.exists()):
        raise BuilderBoundaryUnproven("a path of the profile is not an existing absolute plain path")
    real = Path(os.path.realpath(path))
    if _within(Path(os.path.realpath(Path.home())), real):
        raise BuilderBoundaryUnproven("a path of the profile holds the home folder")
    return str(real)


def codex_builder_argv(checkout: Path, scratch: Path, reads: Sequence[Path]) -> list[str]:
    """The argv without the prompt: only ``checkout`` and ``scratch`` are writable, only they, ``reads`` and what
    Python and git need are readable, and the network is off. Like the review prefix it holds ``UNPROVEN`` and
    does not start: ``require_builder_boundary`` returns the argv that does."""
    table = {":minimal": "read", **dict.fromkeys(_HOMEBREW, "read")}
    table.update({_row_path(path, folder=False): "read" for path in reads})
    table.update({_row_path(path, folder=True): "write" for path in (checkout, scratch)})
    rows = ",".join(f"{json.dumps(path, ensure_ascii=False)}={json.dumps(access)}" for path, access in table.items())
    return ["codex", "exec", "--json", "-c", f'default_permissions="{_PROFILE}"',
            "-c", f"permissions.{_PROFILE}.filesystem={{{rows}}}",
            "-c", f"permissions.{_PROFILE}.network={{enabled=false}}", *_closed_args(checkout)]


def require_builder_boundary(argv: Sequence[str], cwd: Path, env: Mapping[str, str]) -> list[str]:
    """Call right before each start, with its cwd (the checkout) and env. Returns the argv to start: every MCP
    server off, and the boundary proven with ``codex sandbox``, no model. Else ``BuilderBoundaryUnproven``."""
    options = list(argv[3:])
    if (list(argv[1:3]) != ["exec", "--json"] or len(options) % 2 or set(options[::2]) - _FLAGS
            or f'default_permissions="{_PROFILE}"' not in options):
        raise BuilderBoundaryUnproven("the argv was not built for a builder")
    if set(env) - {*_HOST_NAMES, *_LANE_NAMES}:
        raise BuilderBoundaryUnproven("the environment holds a name that is not on the list")
    try:
        started = closed_review_argv(argv, cwd, dict(env))  # its read deny looks for the review profile: nothing to prove here
        _prove(started, Path(os.path.realpath(cwd)), dict(env))
    except ReadDenyUnavailable as exc:  # also a server that is not off; the text names no path
        raise BuilderBoundaryUnproven(str(exc)) from None
    except subprocess.TimeoutExpired:
        raise BuilderBoundaryUnproven("the check timed out") from None
    except (OSError, ValueError):
        raise BuilderBoundaryUnproven("the check could not be run") from None
    return started


@contextlib.contextmanager
def _local_port() -> Iterator[str]:
    """A port that listens on this machine, as the name bash connects to."""
    with socket.create_server(("127.0.0.1", 0), backlog=8) as server:
        yield f"/dev/tcp/127.0.0.1/{server.getsockname()[1]}"


def _prove(argv: Sequence[str], here: Path, env: dict[str, str]) -> None:
    """The same actions outside and inside the sandbox: a refusal counts only for what works outside."""
    config = [part for flag, value in zip(argv[3::2], argv[4::2]) if flag == "-c" for part in (flag, value)]
    git = here / ".git"
    if git.is_symlink() or not git.exists():
        raise BuilderBoundaryUnproven("the checkout has no .git of its own")
    with tempfile.TemporaryDirectory(prefix=".vnx-builder-check-", dir=here.parent) as folder, _local_port() as port:
        canary, made = Path(folder, "canary"), [Path(folder, "write")]
        canary.write_text("invented\n", encoding="utf-8")
        if git.is_dir():  # a linked worktree has a file there: open that one, it says which repository git uses
            made.append(git := git / Path(folder).name)
        check = ["/bin/bash", "-p", "-c", _CHECK, "check", *map(str, (here, canary, made[0], git)), port]

        def run(command: list[str]) -> int:
            quiet = dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.DEVNULL)
            try:
                return subprocess.run(command, cwd=here, env=env, timeout=_CHECK_TIMEOUT, **quiet).returncode
            finally:
                for path in made:
                    path.unlink(missing_ok=True)

        if run(check) != _ALL_WORK:
            raise BuilderBoundaryUnproven("an action of the check does not work outside the sandbox")
        code = run([argv[0], "sandbox", *config, "--", *check])
    if not _ONLY_LISTS <= code <= _ALL_WORK or not code & 1:
        raise BuilderBoundaryUnproven(f"the checkout does not list in the sandbox (exit {code})")
    if code != _ONLY_LISTS:
        raise BuilderBoundaryUnproven("; ".join(kind for bit, kind in _OPEN.items() if code & bit))
