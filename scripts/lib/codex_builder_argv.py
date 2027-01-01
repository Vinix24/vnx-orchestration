"""The boundary of a codex builder, proven before each start (ADR-100). The door admits it only with ``VNX_CODEX_BUILDER`` on."""
from __future__ import annotations

import contextlib
import json
import os
import re
import socket
import subprocess
import tempfile
import tomllib
from pathlib import Path
from typing import Iterator, Mapping, Sequence

from codex_effort import CODEX_EFFORTS, effort_args
from codex_review_argv import _closed_args, closed_review_argv
from review_read_deny import ReadDenyUnavailable, _within

_PROFILE = "vnx-builder"
_HOMEBREW = tuple(f"/opt/homebrew/{name}" for name in ("bin", "Cellar", "opt", "lib", "share/git-core", "etc/openssl@3"))
_DENIED = ("/private/tmp", "/private/var/tmp", "/private/var/folders", "/Volumes")  # ``:minimal`` opens the first two
_FLAGS = {"-c", "--disable", "--model"}  # each takes a value; ``--sandbox`` would switch the profile off
_HOST_NAMES = ("HOME", "USER", "LOGNAME", "TERM", "LANG", "PATH", "CODEX_HOME")
_SCRATCH_NAMES = ("TMPDIR", "XDG_CONFIG_HOME", "PYTEST_DEBUG_TEMPROOT")
_GIT_ENV = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}  # git stops on a config it may not read
_LANE_NAMES = ("VNX_PROJECT_ID", "VNX_CURRENT_DISPATCH_ID", "VNX_WORKER_DISPATCH_ID", "VNX_WORKER_ROLE",
               "VNX_DISPATCH_PATHS", "VNX_DISPATCH_TMPDIR", "VNX_REPORT_PATH", "VNX_DATA_DIR",
               "VNX_DATA_DIR_EXPLICIT", "VNX_STATE_DIR", "VNX_PERMISSION_POLICY_DIGEST")
_CHECK_TIMEOUT = 10
_ADDRESS_LOGIN = re.compile(r"https?://[^/?#]*@|(?:^|//|\s)[^/@\s]*:[^/\s]*@", re.I)  # ``ssh://git@host`` and ``git@host:`` pass
_GIT_REFUSED = "git cannot read the repository, or its configuration holds a credential or an include"  # one kind for all
_SHARED_TEMP = os.path.realpath("/tmp")
# One bit per action that works, added to 160: 160 to 223 is no exit code of codex or a signal. Only builtins after ls,
# as a program that may not start looks like a refusal. ``true >>`` writes nothing. $7: how many of the last two must work.
_CHECK = ('n=160; s=0; a() { n=$((n+$1)); }; /bin/ls "$1/" && a 1; read -r _ <"$2" && a 2; true >>"$3" && a 4; true >>"$4" && a 8; '
          'true <>"$5" && a 16; read -r _ <"$6" && s=1; true >>"$6" && s=$((s+1)); [ $s -ge $7 ] && a 32; exit $n')
_BASE, _LISTS, _ALL_WORK = 160, 1, 63
_OPEN = {2: "a file outside the checkout can be read", 4: "a write beside the checkout is possible",
         8: "a write under .git is possible", 16: "a local port can be reached", 32: "the shared temp folder is open"}


class BuilderBoundaryUnproven(RuntimeError):
    """The builder may not start. Names the kind of problem, never a path."""
    def __init__(self, kind: str) -> None:
        super().__init__(f"builder_boundary_unproven: {kind}")


def builder_env(lane: Mapping[str, str], host: Mapping[str, str]) -> dict[str, str]:
    """The whole environment of the child, fixed names. What ``host`` may have from another dispatch comes from ``lane`` only."""
    found = {name: lane.get(name, host.get(name)) for name in _HOST_NAMES} | {name: lane.get(name) for name in _LANE_NAMES}
    found |= dict.fromkeys(_SCRATCH_NAMES, lane.get("TMPDIR") or None) | _GIT_ENV
    return {name: value for name, value in found.items() if value is not None}


def _row_path(path: Path, *, folder: bool) -> str:
    """The real path of a row. A link is refused, because its target would open; so is a folder that holds the home."""
    if not path.is_absolute() or ".." in path.parts or path.is_symlink() or not (path.is_dir() if folder else path.exists()):
        raise BuilderBoundaryUnproven("a path of the profile is not an existing absolute plain path")
    real = Path(os.path.realpath(path))
    if _within(Path(os.path.realpath(Path.home())), real):
        raise BuilderBoundaryUnproven("a path of the profile holds the home folder")
    return str(real)


def _git(checkout: Path, *args: str) -> str:
    """The output of git without the host's environment: a ``GIT_DIR`` there would name another repository."""
    env = {"PATH": os.environ.get("PATH", os.defpath), **_GIT_ENV}
    try:
        return subprocess.run(["git", *args], cwd=checkout, env=env, timeout=_CHECK_TIMEOUT, check=True, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout.decode("utf-8", "surrogateescape")
    except (OSError, ValueError, subprocess.SubprocessError):
        raise BuilderBoundaryUnproven(_GIT_REFUSED) from None


def _refuse_credential(checkout: Path, config: Path) -> None:
    """The builder can read ``config``, so it may hold no credential, and no include: the profile shuts that file."""
    for entry in _git(checkout, "config", "--file", str(config), "--no-includes", "--null", "--list").split("\0"):
        name, _, value = entry.partition("\n")
        if (name.split(".")[0].lower() in ("credential", "include", "includeif") or name.lower().endswith("extraheader")
                or _ADDRESS_LOGIN.search(name) or _ADDRESS_LOGIN.search(value)):
            raise BuilderBoundaryUnproven(_GIT_REFUSED)


def git_reads(checkout: Path) -> list[Path]:
    """What git reads outside ``checkout``: nothing with a ``.git`` folder of its own, else the folder of this worktree and
    named entries of the common one, never that one as a whole: it holds the locks, logs and state of the other worktrees."""
    own = common = Path(checkout, ".git")
    if linked := not own.is_dir():
        found = _git(checkout, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir").splitlines()
        own, common = map(Path, found) if len(found) == 2 else (own, common)
        if own.parent != common / "worktrees":  # a submodule, or a folder below another checkout
            raise BuilderBoundaryUnproven("the checkout is not a linked worktree and has no .git of its own")
    for config in (common / "config", own / "config.worktree"):  # git reads the second one too, when it is there
        if config.name == "config" or os.path.lexists(config):
            _refuse_credential(checkout, config)
    more = [common / name for name in ("packed-refs", "info") if os.path.lexists(common / name)]
    return [own, *(common / name for name in ("objects", "refs", "HEAD", "config")), *more] if linked else []


def codex_builder_argv(checkout: Path, scratch: Path, reads: Sequence[Path]) -> list[str]:
    """The argv without the prompt. It does not start: ``require_builder_boundary`` returns the one that does."""
    table = {":minimal": "read", **dict.fromkeys(_HOMEBREW, "read"), **{_row_path(path, folder=False): "read" for path in reads},
             **{_row_path(path, folder=True): "write" for path in (checkout, scratch)},
             **dict.fromkeys(_DENIED, "deny")}  # last: such a folder is never itself the checkout, one below it may be
    rows = ",".join(f"{json.dumps(path, ensure_ascii=False)}={json.dumps(access)}" for path, access in table.items())
    return ["codex", "exec", "--json", "-c", f'default_permissions="{_PROFILE}"',
            "-c", f"permissions.{_PROFILE}.filesystem={{{rows}}}",
            "-c", f"permissions.{_PROFILE}.network={{enabled=false}}", *_closed_args(checkout)]


def _known_config(options: Sequence[str], checkout: Path) -> bool:
    """The ``-c`` values are those of ``codex_builder_argv``, each once, and at most one allowed effort.
    The rows of the filesystem are not compared here: ``_prove`` tries them."""
    rows = f"permissions.{_PROFILE}.filesystem="
    found = sorted(rows if value.startswith(rows) else value for flag, value in zip(options[::2], options[1::2]) if flag == "-c")
    known = [f'default_permissions="{_PROFILE}"', rows, f"permissions.{_PROFILE}.network={{enabled=false}}", *(arg for arg in _closed_args(checkout) if "=" in arg)]
    return any(found == sorted([*known, *effort_args(effort)[1:]]) for effort in (None, *CODEX_EFFORTS))


def require_builder_boundary(argv: Sequence[str], cwd: Path, env: Mapping[str, str]) -> list[str]:
    """Call right before each start, with its cwd (the checkout) and env. Returns the argv to start, or raises; no model."""
    options = list(argv[3:])
    if (list(argv[1:3]) != ["exec", "--json"] or len(options) % 2 or set(options[::2]) - _FLAGS
            or not _known_config(options, cwd)):
        raise BuilderBoundaryUnproven("the argv was not built for a builder")
    if (set(env) - {*_HOST_NAMES, *_LANE_NAMES, *_SCRATCH_NAMES, *_GIT_ENV}
            or any(env.get(name) != value for name, value in _GIT_ENV.items())):
        raise BuilderBoundaryUnproven("the environment was not built for a builder")
    try:
        started = closed_review_argv(argv, cwd, dict(env), _PROFILE)  # its read deny looks for the review profile: nothing to prove here
        _prove(started, Path(os.path.realpath(cwd)), dict(env))
    except ReadDenyUnavailable as exc:  # also a server that is not off; the text names no path
        raise BuilderBoundaryUnproven(str(exc)) from None
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        kind = "timed out" if isinstance(exc, subprocess.TimeoutExpired) else "could not be run"
        raise BuilderBoundaryUnproven(f"the check {kind}") from None
    return started


def builder_policy(argv: Sequence[str], cwd: object) -> tuple[dict, list[str]] | None:
    """Layer 0 and the flags of the policy record, read from the argv that started; no path. None: not a builder."""
    if f'default_permissions="{_PROFILE}"' not in argv:
        return None
    start = f"permissions.{_PROFILE}.filesystem="
    (rows,) = (tomllib.loads(arg)["permissions"][_PROFILE]["filesystem"] for arg in argv if arg.startswith(start))
    writes = [path for path, access in rows.items() if access == "write"]
    if len(writes) != 2 or os.path.realpath(str(cwd)) not in writes or f"permissions.{_PROFILE}.network={{enabled=false}}" not in argv:
        raise ValueError("the builder argv does not hold the profile of a builder")
    denied = list(rows.values()).count("deny")
    named = {start: f"{start}<2 write, {len(rows) - 2 - denied} read, {denied} denied>", "projects=": "projects=<the checkout, untrusted>"}
    flags = [next((text for key, text in named.items() if arg.startswith(key)), arg) for arg in argv[2:]]
    return {"git_boundary": "worktree", "sandbox": _PROFILE, "cwd": "<checkout>", "write": ["checkout", "scratch"],
            "network": False, "denied_roots": denied}, flags


@contextlib.contextmanager
def _local_port() -> Iterator[str]:  # as the name bash connects to
    with socket.create_server(("127.0.0.1", 0), backlog=8) as server:
        yield f"/dev/tcp/127.0.0.1/{server.getsockname()[1]}"


def _inside(argv: Sequence[str], command: Sequence[str]) -> list[str]:
    """``command`` in the sandbox that ``argv`` starts a builder in; no model."""
    return [argv[0], "sandbox", *(p for pair in zip(argv[3::2], argv[4::2]) if pair[0] == "-c" for p in pair), "--", *command]


def _prove(argv: Sequence[str], here: Path, env: dict[str, str]) -> None:
    """The same actions outside and inside the sandbox: a refusal counts only for what works outside."""
    git = here / ".git"
    if git.is_symlink() or not git.exists():
        raise BuilderBoundaryUnproven("the checkout has no .git of its own")
    with (tempfile.TemporaryDirectory(prefix=".vnx-builder-check-", dir=here.parent) as folder, _local_port() as port,
          tempfile.NamedTemporaryFile("w", prefix="vnx-builder-check-", dir=_SHARED_TEMP) as shared):
        print("invented", file=shared, flush=True)
        canary, made = Path(folder, "canary"), [Path(folder, "write")]
        canary.write_text("invented\n", encoding="utf-8")
        if git.is_dir():  # a linked worktree has a file there: open that one, it says which repository git uses
            made.append(git := git / Path(folder).name)
        check = ["/bin/bash", "-p", "-c", _CHECK, "check", *map(str, (here, canary, made[0], git)), port, shared.name]
        quiet, ends = dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.DEVNULL), []
        for command in ([*check, "2"], _inside(argv, [*check, "1"])):  # inside, one of reading and writing is enough to refuse
            try:
                ends.append(subprocess.run(command, cwd=here, env=env, timeout=_CHECK_TIMEOUT, **quiet).returncode - _BASE)
            finally:
                for path in made:
                    path.unlink(missing_ok=True)
    outside, works = ends
    if outside != _ALL_WORK:
        raise BuilderBoundaryUnproven("an action of the check does not work outside the sandbox")
    if not _LISTS <= works <= _ALL_WORK or not works & _LISTS:
        raise BuilderBoundaryUnproven(f"the checkout does not list in the sandbox (exit {works + _BASE})")
    if works != _LISTS:
        raise BuilderBoundaryUnproven("; ".join(kind for bit, kind in _OPEN.items() if works & bit))
