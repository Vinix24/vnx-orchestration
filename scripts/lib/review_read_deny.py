"""Read deny for restricted roots: what a codex review seat may not open (ADR-104 amendment)."""
from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from secret_patterns import mask

REASON = "read_deny_unavailable"


class ReadDenyUnavailable(RuntimeError):
    """The review may not start. Names the kind of problem, never a path."""
    def __init__(self, kind: str) -> None:
        super().__init__(mask(f"{REASON}: {kind}"))


@dataclass(frozen=True)
class ReadDeny:
    denied: tuple[Path, ...] = ()
    kept: tuple[Path, ...] = ()  # readable although it stands below a denied root

    def covers(self, path: str, tree: str) -> bool:  # by its real path; free: inside a tree strictly below that root
        real, top = Path(os.path.realpath(path)), Path(tree)
        return any(_within(real, r) and not (_within(top, r, True) and _within(real, top, True)) for r in self.denied)


def _roots(data: dict, key: str) -> tuple[Path, ...]:
    import content_class  # noqa: PLC0415  looked up per call: tests pin the boundary on this module
    raw = data.get(key)
    if not isinstance(raw, list) or not all(isinstance(item, str) and item.strip() for item in raw):
        raise ReadDenyUnavailable(f"{key} is not a list of non-empty strings")
    try:
        if all(os.path.isabs(os.path.expanduser(item)) for item in raw):  # relative: another folder per cwd
            return tuple(content_class._real(item) for item in raw)
    except (OSError, ValueError):  # a NUL or a lone surrogate
        raise ReadDenyUnavailable(f"{key} holds an unusable path") from None
    raise ReadDenyUnavailable(f"{key} holds a relative path")


def checked_boundary(*, absent_ok: bool = False) -> tuple[dict | None, tuple[Path, ...], tuple[Path, ...]]:
    """(data, client, personal), ``None`` and no roots only for an absent file; ``load_boundary`` hides a broken one.
    ``absent_ok``: an absent root list is empty; a present one must still be good."""
    import content_class  # noqa: PLC0415
    path = content_class.default_boundary_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if path.is_symlink() or (path.parent.is_symlink() and not path.parent.exists()):
            raise ReadDenyUnavailable("the boundary file is a dangling symlink") from None
        return None, (), ()
    except (json.JSONDecodeError, RecursionError):
        raise ReadDenyUnavailable("the boundary file is not valid JSON") from None
    except (OSError, ValueError):
        raise ReadDenyUnavailable("the boundary file cannot be read") from None
    if not isinstance(data, dict) or data.get("version") != content_class.BOUNDARY_VERSION:
        raise ReadDenyUnavailable("the boundary file has an unsupported version")
    lists = {"client_roots": [], "personal_roots": [], **data} if absent_ok else data
    return data, _roots(lists, "client_roots"), _roots(lists, "personal_roots")


def _checkout(here: Path) -> tuple[Path, ...]:
    """(top level, common dir) around ``here``; empty when git names none, so nothing is kept."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        done = subprocess.run(["git", "-C", str(here), "rev-parse", "--path-format=absolute", "--show-toplevel",
                               "--git-common-dir"], capture_output=True, text=True, timeout=10, env=env)
    except (OSError, ValueError, subprocess.SubprocessError):
        return ()
    paths = tuple(Path(os.path.realpath(line)) for line in done.stdout.splitlines())
    return paths if done.returncode == 0 and len(paths) == 2 and _within(here, paths[0]) else ()


def _within(path: Path, root: Path, strictly: bool = False) -> bool:
    from content_class import _folded  # noqa: PLC0415
    return _folded(root) in _folded(path).parents or (not strictly and _folded(root) == _folded(path))


def read_deny(cwd: Path) -> ReadDeny:
    """What a review seat in ``cwd`` may not read, and the checkout under review that stays readable."""
    _, client, personal = checked_boundary()
    if not client and not personal:
        return ReadDeny()
    here = Path(os.path.realpath(cwd))
    checkout = _checkout(here)
    if any(_within(path, root) for path in (here, *checkout) for root in personal):
        raise ReadDenyUnavailable("the checkout is under a personal root")
    for root in client:  # a root is wider than one checkout: keeping it, or its own repository, would open it
        if _within(here, root) and not (checkout and _within(checkout[0], root, strictly=True)):
            raise ReadDenyUnavailable("the working directory is no checkout strictly below its client root")
        if checkout and _within(checkout[1], root) and not _within(
                checkout[1].parent if checkout[1].name == ".git" else checkout[1], root, strictly=True):
            raise ReadDenyUnavailable("the repository is not strictly below its client root")
    return ReadDeny((*client, *personal), tuple(p for p in checkout if any(_within(p, root) for root in client)))
