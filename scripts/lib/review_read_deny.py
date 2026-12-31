"""Read deny for restricted roots and project files: what a review seat may not open (ADR-100 and ADR-104 amendments)."""
from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from project_scope import ENV_VAR
from secret_patterns import mask
from vnx_ids import PROJECT_ID_RE

REASON = "read_deny_unavailable"
FILES_KEY = "review_read_deny"  # {"<project id>": ["path of a file or folder from the git top level"]}
_GIT_TIMEOUT = 10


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
    private: tuple[Path, ...] = ()  # private folders and the shared temp folder: codex rows, never in ``seat_paths``
    others: tuple[Path, ...] = ()  # the other checkouts of the repository, as listed and by their real path

    def covers(self, path: str, tree: str) -> bool:  # by its real path; free: inside a tree strictly below that root
        real, top = Path(os.path.realpath(path)), Path(tree)
        return any(_within(real, r) and not (_within(top, r, True) and _within(real, top, True)) for r in (*self.denied, *self.private))

    def refuses_scratch(self, scratch: Path) -> bool:
        """A restricted root holds no scratch; a private folder may, strictly below itself."""
        real = Path(os.path.realpath(scratch))
        return any(_within(real, r) for r in self.denied) or any(
            _within(real, r) and not _within(real, r, True) for r in self.private)

    def seat_paths(self) -> list[str]:
        """What a seat with text rules may not read; a root that holds the checkout as the entries beside the way to it."""
        # A text seat runs with ``--restricted``: another checkout outside its own is refused already, and
        # sixty of them would not fit in its command line.
        found = [p for p in self.files if _within(p, self.top) or not any(_within(p, o) for o in self.others)]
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
    stats = {Path(e.path): e.stat(follow_symlinks=False) for e in os.scandir(folder)}
    nodes = {path: (at.st_dev, at.st_ino) for path, at in stats.items()}
    return [path for path, node in nodes.items() if node not in way] + [
        path for on_way, node in nodes.items() if node in way[1:] for path in _beside(on_way, way)]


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


def _is_inner_path(item: object) -> bool:
    return (isinstance(item, str) and bool(item.strip()) and item.isprintable() and "~" not in item
            and not os.path.isabs(item) and Path(item).parts != () and ".." not in Path(item).parts)


def _file_lists(data: dict | None) -> dict[str, list[str]]:
    """The project files per project id; only an absent key is empty."""
    lists = {} if data is None or FILES_KEY not in data else data[FILES_KEY]
    if not isinstance(lists, dict) or not all(
            PROJECT_ID_RE.fullmatch(project) and isinstance(items, list) and all(map(_is_inner_path, items)) for project, items in lists.items()):
        raise ReadDenyUnavailable(f"{FILES_KEY} is not a table of project ids with relative paths")
    return lists


def _project(project_id: str | None, checkout: tuple[Path, ...]) -> str:
    """The id of the caller, the environment or the main checkout: a linked worktree under review never names itself."""
    import content_class  # noqa: PLC0415
    found = project_id or os.environ.get(ENV_VAR) or (checkout and content_class._marker_id(checkout[1].parent).project_id)
    if not isinstance(found, str) or not PROJECT_ID_RE.fullmatch(found):
        raise ReadDenyUnavailable("the project is unknown")
    return found


def project_file_names(cwd: Path, project_id: str | None = None, *,
                       read: tuple[dict | None, tuple[Path, ...]] | None = None) -> tuple[str, ...]:
    """The names on the list of the project of ``cwd``, as the boundary file writes them; empty without a list.
    ``read``: the boundary data and checkout a caller already has."""
    data, checkout = read or (checked_boundary()[0], None)
    lists = _file_lists(data)
    if not any(lists.values()):
        return ()
    if checkout is None:
        checkout = _checkout(Path(os.path.realpath(cwd)))
    return tuple(lists.get(_project(project_id, checkout), []))


def _worktrees(top: Path) -> tuple[Path, ...]:
    """The main checkout and every linked worktree of the repository of ``top``, also one whose folder is gone.
    A bare entry has no files. Only a whole listing counts; anything else refuses the start."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        done = subprocess.run(["git", "-C", str(top), "worktree", "list", "--porcelain", "-z"],
                              capture_output=True, timeout=_GIT_TIMEOUT, env=env)
    except (OSError, ValueError, subprocess.SubprocessError):
        raise ReadDenyUnavailable("the worktrees cannot be listed") from None
    if done.returncode != 0:
        raise ReadDenyUnavailable("the worktrees cannot be listed")
    found = []
    for record in done.stdout.split(b"\0\0")[:-1]:  # -z: a NUL ends a line, an empty line ends a worktree
        first, *rest = record.split(b"\0")
        path = Path(os.fsdecode(first.removeprefix(b"worktree ")))
        bare = b"bare" in rest
        if not (first.startswith(b"worktree ") and path.is_absolute() and (bare or any(f.startswith(b"HEAD ") for f in rest))):
            break
        if not bare:
            found.append(path)
    else:
        if done.stdout.endswith(b"\0\0"):
            return tuple(found)
    raise ReadDenyUnavailable("the worktree listing has an unknown shape")


def _project_files(cwd: Path, names: list[str], checkout: tuple[Path, ...], trees: tuple[Path, ...]) -> tuple[Path, ...]:
    """Each name below the top level of the checkout under review, the main checkout and every linked worktree,
    in the spelling of ``cwd`` too, and the real path behind a symlink on the way."""
    if not checkout:
        raise ReadDenyUnavailable("the working directory is no checkout")
    here = Path(os.path.abspath(cwd))
    tops = (checkout[0], *(p for p in (here, *here.parents) if os.path.realpath(p) == str(checkout[0])),
            *trees)
    places = [top / name for top in tops for name in names]
    places += [Path(os.path.realpath(place)) for place in places]
    places = list(dict.fromkeys(places))
    if any(_within(Path(os.path.realpath(cwd)), place) for place in places):
        raise ReadDenyUnavailable("the working directory is in a denied project folder")
    return tuple(places)


def _kept(here: Path, checkout: tuple[Path, ...], roots: Sequence[Path], kind: str) -> tuple[Path, ...]:
    """The checkout paths below ``roots``. A root is wider than one checkout: keeping it, or its own repository, would open it."""
    for root in roots:
        if _within(here, root) and not (checkout and _within(checkout[0], root, strictly=True)):
            raise ReadDenyUnavailable(f"the working directory is no checkout strictly below its {kind}")
        if checkout and _within(checkout[1], root) and not _within(
                checkout[1].parent if checkout[1].name == ".git" else checkout[1], root, strictly=True):
            raise ReadDenyUnavailable(f"the repository is not strictly below its {kind}")
    return tuple(p for p in checkout if any(_within(p, root) for root in roots))


def shared_temp_folder() -> tuple[Path, ...]:
    """The temp folder all Claude Code sessions of this user share: its real path, then as written with ``/tmp``."""
    written = Path("/tmp") / f"claude-{os.getuid()}"
    return tuple(dict.fromkeys((Path(os.path.realpath(written)), written)))


def private_deny(cwd: Path, folders: Sequence[str]) -> ReadDeny:
    """``folders`` (``claude_sandbox.seat_deny_read_paths``) and the shared temp folder, for a seat in ``cwd``."""
    here, shared = Path(os.path.realpath(cwd)), shared_temp_folder()
    checkout = _checkout(here)
    if any(_within(path, shared[0]) for path in (here, *checkout)):
        raise ReadDenyUnavailable("the checkout is in the shared temp folder")
    written = tuple(Path(os.path.abspath(path)) for path in (*folders, *shared))
    real = tuple(Path(os.path.realpath(path)) for path in written)
    return ReadDeny(real, _kept(here, checkout, real, "private folder"), written, top=checkout[0] if checkout else None)


def codex_private_deny(cwd: Path) -> ReadDeny:
    """The same for codex, where a folder that cannot be listed is denied as a whole instead of a refusal.
    The folder of private-name lists refuses: what its links lead to stands outside it and would stay readable."""
    import claude_sandbox  # noqa: PLC0415  it imports this module
    try:
        folders = claude_sandbox.seat_deny_read_paths(unlisted_ok=True)
    except claude_sandbox.LaneUnsandboxed as exc:  # the text names the folder or the list, and no path
        raise ReadDenyUnavailable(str(exc).removeprefix(f"{claude_sandbox.REASON_UNSANDBOXED}: ")) from None
    return private_deny(cwd, folders)


def read_deny(cwd: Path, project_id: str | None = None) -> ReadDeny:
    """What a review seat in ``cwd`` may not read, and the checkout under review that stays readable.
    Empty, private folders too, when the boundary file denies nothing: codex then starts with its ``--sandbox`` flag."""
    data, client, personal = checked_boundary()
    if not any(_file_lists(data).values()) and not client and not personal:
        return ReadDeny()
    here = Path(os.path.realpath(cwd))
    checkout = _checkout(here)
    if any(_within(path, root) for path in (here, *checkout) for root in personal):
        raise ReadDenyUnavailable("the checkout is under a personal root")
    kept = _kept(here, checkout, client, "client root")
    names = project_file_names(cwd, project_id, read=(data, checkout))
    trees = _worktrees(checkout[0]) if names and checkout else ()
    files = _project_files(cwd, names, checkout, trees) if names else ()
    others = tuple(p for tree in trees if os.path.realpath(tree) != str(checkout[0])
                   for p in (tree, Path(os.path.realpath(tree))))
    private = codex_private_deny(cwd)
    return ReadDeny((*client, *personal, *files),  # absent ones too: a test can make the file after the start
        tuple(dict.fromkeys((*kept, *private.kept))),
        tuple(Path(os.path.expanduser(item)) for key in ("client_roots", "personal_roots") for item in data[key]),
        files, checkout[0] if checkout else None, tuple(dict.fromkeys((*private.denied, *private.written))), others)
