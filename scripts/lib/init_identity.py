"""The project id that ``vnx init`` gives a folder, for both entries (OI-3844, OI-3845).

A folder that is the top of its own git repository takes no id from a marker above
that top. Only ``init`` uses this; every other command walks as before (vnx_paths).
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Tuple

import vnx_identity
import vnx_paths
from governance_audit import log_init_identity
from project_id_derivation import PROJECT_FILE_NAME, derive_project_id

_PHRASES = {"marker": "a parent marker", "registry": "the registry", "git_remote": "the git remote"}


@dataclass(frozen=True)
class IdentityChoice:
    project_id: str
    source: str  # explicit | marker | registry | git_remote | folder_name
    ignored_marker: Optional[Path] = None


def holds_own_store(root: Path) -> bool:
    local = root / ".vnx-data"
    return any((local / part).exists() for part in (PROJECT_FILE_NAME, "state/runtime_coordination.db"))


def _marker_id(folder: Path) -> Optional[str]:
    try:
        first = (folder / PROJECT_FILE_NAME).read_text(encoding="utf-8").splitlines()[0].strip()
    except (OSError, IndexError, UnicodeDecodeError):
        return None  # every caller treats None as "no id here" or refuses
    return first if vnx_identity.ID_REGEX.fullmatch(first) else None


def _main_checkout(root: Path) -> Optional[Path]:
    """The main checkout of a linked worktree; None for a repository or submodule."""
    dot_git = root / ".git"
    if not dot_git.is_file():
        return None
    text = dot_git.read_text(encoding="utf-8").strip()
    if not text.startswith("gitdir:"):
        raise ValueError(f"cannot read which repository {dot_git} belongs to")
    git_dir = (root / text[len("gitdir:"):].strip()).resolve()
    if not (git_dir / "commondir").is_file():
        return None
    common = (git_dir / (git_dir / "commondir").read_text(encoding="utf-8").strip()).resolve()
    return common.parent if common.name == ".git" else None


def _registry_id(roots: Tuple[Path, ...]) -> Optional[str]:
    """The id of the registry row for exactly one of ``roots``, first root first."""
    path = Path.home() / ".vnx" / "projects.json"
    if not path.exists():
        return None
    registry = vnx_identity._load_registry(path)
    rows = registry.get("projects") if isinstance(registry, dict) else None
    if not isinstance(rows, list):
        raise ValueError(f"the registry {path} cannot be read: repair it, or name the id with VNX_PROJECT_ID")
    for root in roots:
        for row in rows:
            own = row.get("path") if isinstance(row, dict) else None
            if not own or Path(own).expanduser().resolve() != root or row.get("project_id") is None:
                continue
            pid = row["project_id"]
            if not isinstance(pid, str) or not vnx_identity.ID_REGEX.fullmatch(pid):
                raise ValueError(f"the registry {path} holds an invalid project id for {root}: {pid!r}")
            return pid
    return None


def _walked_choice(root: Path) -> Optional[Tuple[str, str]]:
    """A folder that is no repository of its own: the walk of every other command."""
    pid = vnx_paths._resolve_state_project_id(root)
    if not pid:
        return None
    nearest = next((f for f in (root, *root.parents) if (f / PROJECT_FILE_NAME).is_file()), None)
    if nearest is not None and _marker_id(nearest) == pid:
        return pid, "marker"
    return pid, "git_remote" if pid == vnx_paths._project_id_from_git_remote(root) else "registry"


def _repository_choice(root: Path, main: Optional[Path]) -> Optional[Tuple[str, str]]:
    if main is not None and (main / PROJECT_FILE_NAME).exists():
        pid = _marker_id(main)
        if pid is None:
            raise ValueError(f"the marker of the main checkout {main} holds no valid project id")
        return pid, "marker"
    pid = _registry_id((root,) if main is None else (root, main))
    if pid:
        return pid, "registry"
    pid = vnx_paths._project_id_from_git_remote(root)
    return (pid, "git_remote") if pid else None


def choose_identity(root: Path, explicit: Optional[str]) -> IdentityChoice:
    """Explicit id, marker at the root, registry, git remote, folder name."""
    root = root.resolve()
    own_top = (root / ".git").exists()
    main = _main_checkout(root) if own_top else None
    if explicit:
        found = derive_project_id(root, explicit=explicit), "explicit"
    elif _marker_id(root):
        found = _marker_id(root), "marker"
    else:
        found = _repository_choice(root, main) if own_top else _walked_choice(root)
    pid, source = found or (derive_project_id(root), "folder_name")
    aside = None
    if own_top:
        above = [*root.parents, *(main.parents if main else ())]
        aside = next((f for f in above if f != main and (f / PROJECT_FILE_NAME).is_file()), None)
        if aside is not None and _marker_id(aside) == pid:
            aside = None
    return IdentityChoice(pid, source, aside)


def _claim_and_mark(root: Path, choice: IdentityChoice, claim_store: bool,
                    write_marker: Callable[[Path, str], bool]) -> None:
    pid = choice.project_id
    store = Path(os.environ.get("VNX_DATA_HOME") or Path.home() / ".vnx-data").expanduser() / pid
    claimed = False
    if claim_store:
        try:
            store.mkdir(parents=True)  # atomic claim: one of two same-named folders wins
            claimed = True
        except FileExistsError:
            if choice.source == "folder_name" or not store.is_dir():
                raise ValueError(
                    f"project id {pid!r} (from the folder name) is in use: {store} exists. "
                    "Choose another one: VNX_PROJECT_ID=<id> vnx init"
                ) from None
    try:
        write_marker(root, pid)
    except OSError:
        if claimed:
            store.rmdir()
        raise


def claim_init_identity(root: Path, explicit: Optional[str], *, claim_store: bool,
                        write_marker: Callable[[Path, str], bool]) -> str:
    """Choose the id, claim its store, write the marker and put the choice on record.

    A marker that already holds the id means nothing is chosen: no claim, no line.
    Raises ValueError for an invalid id, an unreadable source or a folder name in use.
    """
    root = root.resolve()
    if _marker_id(root) and (not explicit or explicit == _marker_id(root)):
        return _marker_id(root)
    choice = choose_identity(root, explicit)
    _claim_and_mark(root, choice, claim_store, write_marker)
    pid = choice.project_id
    if choice.ignored_marker is not None:
        outer = _marker_id(choice.ignored_marker) or "<id>"
        print(f"[init] left the marker in {choice.ignored_marker} aside: this repository gets its own id. "
              f"To join that project, delete {root / PROJECT_FILE_NAME} and run: "
              f"VNX_PROJECT_ID={outer} vnx init (pip CLI: add --force)")
    try:
        store = vnx_paths.resolve_project_data_root(pid, root)
        if choice.source != "folder_name":
            phrase = _PHRASES.get(choice.source, "VNX_PROJECT_ID or --project-id")
            print(f"[init] project id {pid!r} from {phrase}: store {store}")
        log_init_identity(store, root=root, project_id=pid, source=choice.source,
                          ignored_marker=choice.ignored_marker)
    except (OSError, ValueError) as exc:
        print(f"[init] the choice of project id {pid!r} is not on record: {exc}. "
              f"The marker in {root} holds.")
    return pid
