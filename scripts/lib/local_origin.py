"""The local origin of a project without GitHub, and the hook that guards its protected branches (ADR-124, decision 1).

The hook guards against mistakes and is not a lock. ``git -c core.hooksPath=<elsewhere>`` goes around it, and
``git branch -C <other> <protected>`` does so too: git starts no hook for a forced copy. Decision 12 finds both.
A refusal, or a question that git does not answer, raises ``LocalOriginError``.
An ``OSError`` of the disk goes to the caller.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path
from typing import NamedTuple, Optional, Sequence, Union

PROTECTED_KEY = "vnx.protected"
HOOK_NAME = "reference-transaction"
GIT_TIMEOUT_S = 60
_MARKER = "# VNX local origin guard (ADR-124, decision 1), written by scripts/lib/local_origin.py."
# A case-insensitive disk keeps refs/heads/MAIN and refs/heads/main in one file, so names are compared in lower case.
# The prune of a loose ref is the one delete that goes through; a real delete holds packed-refs.lock at this moment.
HOOK_TEXT = f"""#!/bin/sh
{_MARKER}
[ "$1" = prepared ] || exit 0
names=$(git config --get-all {PROTECTED_KEY}) || names=
names=$(printf '%s\\n' "$names" | LC_ALL=C tr A-Z a-z)
why="it is protected and only VNX moves it"
[ -n "$names" ] || why="the list {PROTECTED_KEY} is empty or cannot be read, so every branch stays where it is"
while read -r old new ref; do
  case $ref in refs/heads/*) ;; *) continue ;; esac
  name=$(printf '%s\\n' "${{ref#refs/heads/}}" | LC_ALL=C tr A-Z a-z)
  if [ -n "$names" ] && [ -n "$name" ]; then
    case "
$names
" in *"
$name
"*) ;; *) continue ;; esac
  fi
  now=$(git rev-parse -q --verify "$ref")
  [ -n "$now" ] && [ "$new" = "$now" ] && continue
  case $new in
    *[!0]*) ;;
    *) dir=$(git rev-parse --git-common-dir)
       [ "$old" = "$now" ] && [ -f "$dir/$ref" ] && [ ! -e "$dir/packed-refs.lock" ] &&
         grep -Fqx "$now $ref" "$dir/packed-refs" 2>/dev/null && continue ;;
  esac
  echo "VNX refused to move $ref: $why" >&2
  exit 1
done
exit 0
"""
PathLike = Union[str, Path]


class LocalOriginError(RuntimeError):
    """A refusal, or a question that git did not answer."""


class HookState(NamedTuple):
    in_use: bool
    reason: str  # "" when in use; else the folder that git looks in and the setting that chose it


def git(repository: PathLike, *args: str, ok: Sequence[int] = (0,),
        keep_config: bool = False) -> "subprocess.CompletedProcess[str]":
    """Git in the named repository; an exit code outside ``ok`` raises. ``GIT_DIR`` of a hook that started us beats ``-C``."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or (keep_config and k.startswith("GIT_CONFIG_"))}
    try:
        done = subprocess.run(["git", "-C", str(repository), *args], capture_output=True, text=True,
                              errors="surrogateescape", stdin=subprocess.DEVNULL, timeout=GIT_TIMEOUT_S, env=env)
    except subprocess.TimeoutExpired as exc:
        raise LocalOriginError(f"git in {repository} gave no answer in {GIT_TIMEOUT_S} s; what it did is unknown") from exc
    except (OSError, ValueError) as exc:
        raise LocalOriginError(f"git did not start in {repository}: {exc}") from exc
    if done.returncode not in ok:
        raise LocalOriginError(f"git in {repository} ended with {done.returncode}: {done.stderr.strip()}")
    return done


def check_branch_name(name: str) -> None:
    """Refuse what git refuses, and a shorthand such as ``@{-1}`` that git turns into another name."""
    if git("/", "check-ref-format", "--branch", name).stdout != f"{name}\n":
        raise LocalOriginError(f"not a plain branch name: {name!r}")


def _check_list(protected: Sequence[str]) -> None:
    if isinstance(protected, str) or not protected:
        raise LocalOriginError("the protected branches have to be a list with at least one name")
    for name in protected:
        check_branch_name(name)
        if not name.isascii():
            raise LocalOriginError(f"the hook cannot compare a name outside ASCII on every disk: {name!r}")


def common_folder(repository: PathLike, *, bare: Optional[bool] = None) -> Path:
    """The common git folder, when ``repository`` is itself a bare repository or the top of a checkout.

    A folder inside another repository is refused: git would answer for the repository around it.
    """
    is_bare, git_dir, common = (git(repository, "rev-parse", "--path-format=absolute", "--is-bare-repository",
                                    "--git-dir", "--git-common-dir").stdout.splitlines() + [""] * 3)[:3]
    own = git_dir if is_bare == "true" else git(
        repository, "rev-parse", "--path-format=absolute", "--show-toplevel").stdout.rstrip("\n")
    if not own or not common or Path(own).resolve() != Path(repository).resolve():
        raise LocalOriginError(f"{repository} is not itself a repository; git answers for {own}")
    if bare is not None and bare != (is_bare == "true"):
        raise LocalOriginError(f"{repository} is {'not ' if bare else ''}a bare repository")
    return Path(common)


def _own_list(repository: PathLike) -> "list[str]":
    return [n for n in git(repository, "config", "--local", "--get-all", PROTECTED_KEY, ok=(0, 1)).stdout.splitlines() if n]


def _add_names(repository: PathLike, protected: Sequence[str]) -> None:
    """Add what is missing and take nothing away, so that a second call never protects less."""
    present = _own_list(repository)
    for name in dict.fromkeys(protected):
        if name not in present:
            git(repository, "config", "--local", "--add", PROTECTED_KEY, name)


def _hook_owner(hook: Path) -> str:
    """``absent``, ``ours`` (by its marker, also when changed) or ``other``; a link is never ours."""
    if not os.path.lexists(hook):
        return "absent"
    if hook.is_symlink() or not hook.is_file():
        return "other"
    return "ours" if _MARKER.encode() in hook.read_bytes().splitlines() else "other"


def _hook_starts(hook: Path) -> bool:
    return _hook_owner(hook) == "ours" and hook.read_bytes() == HOOK_TEXT.encode() and os.access(hook, os.X_OK)


def _write_hook(hook: Path) -> None:
    if _hook_starts(hook):
        return
    hook.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=hook.parent, prefix=".vnx-") as folder:
        staged = Path(folder) / HOOK_NAME
        staged.write_text(HOOK_TEXT, encoding="utf-8")  # vnx-atomic-write: staged, executable before the replace
        staged.chmod(0o755)
        os.replace(staged, hook)


def create(path: PathLike, protected: Sequence[str], *, object_format: str = "sha1") -> Path:
    """Make the bare repository, or repair the hook of the one that is there. Anything else at ``path`` is refused.

    ``object_format`` has to be that of the checkout: git moves nothing between two formats.
    """
    _check_list(protected)
    path = Path(path).absolute()
    path = path.parent.resolve() / path.name
    if os.path.lexists(path) and (path.is_symlink() or not path.is_dir() or any(path.iterdir())):
        return _repair(path, protected, object_format)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".vnx-origin-") as folder:
        fresh = Path(folder) / "origin"  # complete before it gets its name: a crash leaves no half origin
        git(folder, "init", "-q", "--bare", "--template=", f"--object-format={object_format}",
            f"--initial-branch={protected[0]}", str(fresh))
        _add_names(fresh, protected)
        git(fresh, "config", "--local", "core.hooksPath", str(path / "hooks"))
        _write_hook(fresh / "hooks" / HOOK_NAME)
        os.replace(fresh, path)
    return path


def _repair(path: Path, protected: Sequence[str], object_format: str) -> Path:
    if path.is_symlink() or not path.is_dir():
        raise LocalOriginError(f"{path} holds something else")
    hooks = common_folder(path, bare=True) / "hooks"
    if not _own_list(path) and _hook_owner(hooks / HOOK_NAME) != "ours":
        raise LocalOriginError(f"{path} is a bare repository that VNX did not make")
    found = git(path, "rev-parse", "--show-object-format").stdout.strip()
    if found != object_format:
        raise LocalOriginError(f"{path} has the object format {found}, not {object_format}")
    _add_names(path, protected)
    if git(path, "config", "--local", "--get-all", "core.hooksPath", ok=(0, 1)).stdout != f"{hooks}\n":
        git(path, "config", "--local", "--replace-all", "core.hooksPath", str(hooks))
    _write_hook(hooks / HOOK_NAME)
    return path


def _hooks_folder(repository: PathLike, *, keep_config: bool = False) -> Path:
    return Path(repository).absolute() / git(repository, "rev-parse", "--path-format=absolute", "--git-path", "hooks",
                                             keep_config=keep_config).stdout.rstrip("\n")


def _checkout_hook(checkout: PathLike) -> Path:
    """Our place in the checkout. A folder outside it serves other repositories too, and there the hook,
    without a list, would stop every branch."""
    common, folder = common_folder(checkout, bare=False).resolve(), _hooks_folder(checkout).resolve()
    if not any(folder.is_relative_to(home) for home in (common, Path(checkout).resolve())):
        raise LocalOriginError(f"git takes the hooks of {checkout} from {folder}, which other repositories can share")
    return folder / HOOK_NAME


def guard_checkout(checkout: PathLike, protected: Sequence[str]) -> None:
    """Put the list and the hook in a checkout; a linked worktree shares both with its main checkout.

    With a relative ``core.hooksPath`` each worktree has a hooks folder of its own; ask ``hooks_in_use`` for each.
    """
    _check_list(protected)
    hook = _checkout_hook(checkout)
    if _hook_owner(hook) == "other":
        raise LocalOriginError(f"{hook} is not ours")
    _add_names(checkout, protected)
    _write_hook(hook)


def unguard_checkout(checkout: PathLike) -> None:
    """Take our hook away, and then our list: the other order would stop every branch in between."""
    hook = _checkout_hook(checkout)
    if _hook_owner(hook) == "ours":
        hook.unlink()
    if git(checkout, "config", "--local", "--get-all", PROTECTED_KEY, ok=(0, 1)).returncode == 0:
        git(checkout, "config", "--local", "--unset-all", PROTECTED_KEY)


def hooks_in_use(repository: PathLike) -> HookState:
    """Whether git, started from this process, starts our hook there, and which setting is in its way."""
    common_folder(repository)
    folder = _hooks_folder(repository, keep_config=True)
    if _hook_starts(folder / HOOK_NAME):
        return HookState(True, "")
    found = git(repository, "config", "--show-scope", "--show-origin", "-z", "--get", "core.hooksPath",
                ok=(0, 1), keep_config=True).stdout.split("\0")
    chosen = "no core.hooksPath is set"
    if len(found) >= 3:
        place = "the environment" if found[0] == "command" else f"the {found[0]} configuration, {found[1]}"
        chosen = f"core.hooksPath={found[2]} comes from {place}"
    return HookState(False, f"git finds no working VNX hook in {folder}: {chosen}")
