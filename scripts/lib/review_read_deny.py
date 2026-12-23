"""Read deny for restricted roots and project files: what a review seat may not open (ADR-100 and ADR-104 amendments)."""
from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from project_scope import ENV_VAR
from secret_patterns import mask
from vnx_ids import PROJECT_ID_RE

REASON = "read_deny_unavailable"
FILES_KEY = "review_read_deny"  # {"<project id>": ["path of a file or folder from the git top level"]}


class ReadDenyUnavailable(RuntimeError):
    """The review may not start. Names the kind of problem, never a path."""
    def __init__(self, kind: str) -> None:
        super().__init__(mask(f"{REASON}: {kind}"))


@dataclass(frozen=True)
class ReadDeny:
    denied: tuple[Path, ...] = ()
    kept: tuple[Path, ...] = ()  # readable although it stands below a denied root
    written: tuple[Path, ...] = ()  # the roots, first in ``denied``, as the boundary file writes them
    files: tuple[Path, ...] = ()  # the project files, also absent ones: as named and by their real path
    top: Path | None = None

    def covers(self, path: str, tree: str) -> bool:  # by its real path; free: inside a tree strictly below that root
        real, top = Path(os.path.realpath(path)), Path(tree)
        return any(_within(real, r) and not (_within(top, r, True) and _within(real, top, True)) for r in self.denied)

    def seat_paths(self) -> list[str]:
        """What a seat with text rules may not read. A deny wins there, so a root that holds the checkout is
        replaced by the entries beside the way to it."""
        found = list(self.files)
        try:  # the way by identity: a root in other capitals is the same folder
            way = [(st.st_dev, st.st_ino) for st in map(os.stat, (self.top, *self.top.parents) if self.top else ())]
            for written, root in zip(self.written, self.denied):
                for entry in _beside(root, way) if self.top and _within(self.top, root, True) else [root]:
                    found += [entry, written / entry.relative_to(root)]
        except OSError:
            raise ReadDenyUnavailable("a folder on the way to the checkout cannot be listed") from None
        return sorted({str(path) for path in found})


def _beside(folder: Path, way: list[tuple[int, int]]) -> list[Path]:
    """Every entry below ``folder`` that is neither the checkout ``way[0]`` nor a real folder above it."""
    found: list[Path] = []
    for entry in os.scandir(folder):
        at = entry.stat(follow_symlinks=False)
        if (at.st_dev, at.st_ino) not in way:
            found.append(Path(entry.path))
        elif (at.st_dev, at.st_ino) != way[0]:
            found += _beside(Path(entry.path), way)
    return found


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
    except (OSError, ValueError, RecursionError):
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


def _is_inner_path(item: object) -> bool:
    return (isinstance(item, str) and bool(item.strip()) and item.isprintable() and "~" not in item
            and not os.path.isabs(item) and Path(item).parts != () and ".." not in Path(item).parts)


def _file_lists(data: dict | None) -> dict[str, list[str]]:
    """The project files per project id; only an absent key is empty."""
    lists = {} if data is None or FILES_KEY not in data else data[FILES_KEY]
    if not isinstance(lists, dict) or not all(
            PROJECT_ID_RE.fullmatch(project) and isinstance(items, list) and all(map(_is_inner_path, items))
            for project, items in lists.items()):
        raise ReadDenyUnavailable(f"{FILES_KEY} is not a table of project ids with relative paths")
    return lists


def _project(project_id: str | None, checkout: tuple[Path, ...]) -> str:
    """The id of the caller, else of the environment, else of the main checkout: a linked worktree under review
    does not name itself. No id is a refusal: which files to deny is then unknown."""
    import content_class  # noqa: PLC0415
    found = project_id or os.environ.get(ENV_VAR)
    if not found and checkout:
        found = content_class._marker_id(checkout[1].parent).project_id
    if not isinstance(found, str) or not PROJECT_ID_RE.fullmatch(found):
        raise ReadDenyUnavailable("the project is unknown")
    return found


def _project_files(cwd: Path, names: list[str], checkout: tuple[Path, ...]) -> tuple[Path, ...]:
    """Each name below the top level, in the spelling of ``cwd`` too, and the real path behind a symlink on the way."""
    if not checkout:
        raise ReadDenyUnavailable("the working directory is no checkout")
    here = Path(os.path.abspath(cwd))
    tops = (checkout[0], *(p for p in (here, *here.parents) if os.path.realpath(p) == str(checkout[0])))
    places = [top / name for top in tops for name in names]
    places += [Path(os.path.realpath(place)) for place in places]
    if any(_within(Path(os.path.realpath(cwd)), place) for place in places):
        raise ReadDenyUnavailable("the working directory is in a denied project folder")
    return tuple(dict.fromkeys(places))


def _absent(path: Path) -> bool:
    try:
        os.lstat(path)
    except OSError as exc:  # with any other error it may be there, and it stays denied
        return isinstance(exc, (FileNotFoundError, NotADirectoryError))
    return False


def read_deny(cwd: Path, project_id: str | None = None) -> ReadDeny:
    """What a review seat in ``cwd`` may not read, and the checkout under review that stays readable."""
    data, client, personal = checked_boundary()
    lists = _file_lists(data)
    if not client and not personal and not any(lists.values()):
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
    names = lists.get(_project(project_id, checkout), []) if any(lists.values()) else []
    files = _project_files(cwd, names, checkout) if names else ()
    return ReadDeny(
        (*client, *personal, *(p for p in files if not _absent(p))),
        tuple(p for p in checkout if any(_within(p, root) for root in client)),
        tuple(Path(os.path.expanduser(item)) for key in ("client_roots", "personal_roots") for item in data[key]),
        files, checkout[0] if checkout else None)
