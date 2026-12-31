"""``store:split`` (OI-3843), read-only: both places are resolved as the two sides do."""
from __future__ import annotations

import os
import shlex
from pathlib import Path
from typing import Tuple
import vnx_paths
from project_scope import resolve_stamp_project_id

#: Files a reader makes by itself: they are no store.
_NOISE_NAMES = {"cli_invocations.ndjson", ".DS_Store"}
_NOISE_SUFFIXES = (".lock", "-wal", "-shm")


def _raise(exc: OSError) -> None:
    raise exc


def _files(root: Path):
    for current, dirs, files in os.walk(root, onerror=_raise):
        yield from (Path(current) / n for n in dirs if (Path(current) / n).is_symlink())
        yield from (Path(current) / n for n in files
                    if n not in _NOISE_NAMES and not n.endswith(_NOISE_SUFFIXES))


def _stage_dir(project_id: str) -> Path:
    # The last lines of dispatch_cli._resolve_data_dir; importing it pulls in the whole door.
    explicit = os.environ.get("VNX_DATA_DIR", "")
    if os.environ.get("VNX_DATA_DIR_EXPLICIT") == "1" and explicit:
        return Path(explicit).resolve()
    return vnx_paths.resolve_central_data_dir(project_id)


def only_staged_bundles(store: Path) -> bool:
    """True when *store* holds nothing but what ``vnx dispatch stage`` wrote."""
    return all(not f.is_symlink() and f.relative_to(store).parts[0] == "dispatches" for f in _files(store))


def check_store_split(project_dir: Path) -> Tuple[str, str]:
    """``(PASS|FAIL|WARN, detail)`` for the project at *project_dir*."""
    root = Path(project_dir)
    local = root / ".vnx-data"
    try:
        if not local.is_symlink() and not local.exists():
            return "PASS", "the project has no store of its own"
        own = local.resolve(strict=True)
        if own == (Path.home() / ".vnx-data").resolve() or next(_files(own), None) is None:
            return "PASS", f"{local} holds no store"
        pid = resolve_stamp_project_id(None, local / "state" / "runtime_coordination.db")
        stage = _stage_dir(pid).resolve()
        reads = vnx_paths.resolve_data_root(root).resolve()
        pinned = os.environ.get("VNX_DATA_DIR_EXPLICIT") == "1"
        if stage == own or (reads == stage and (
                pinned or (stage / "state" / "runtime_coordination.db").is_file())):
            return "PASS", f"the project and `vnx dispatch stage` share {stage}"
        head = f"the store is split: {local} and {stage} (where `vnx dispatch stage` writes)"
        if vnx_paths.resolve_project_data_root(pid).resolve() != stage:
            return "FAIL", f"{head}; unset VNX_DATA_HOME, which `vnx dispatch stage` does not follow"
        if stage.exists() and not only_staged_bundles(stage):
            return "FAIL", f"{head}; both hold a store, move one of them aside by hand"
    except Exception as exc:  # vnx-silent-except: surfaced as WARN, never as PASS
        return "WARN", f"could not measure whether the store is split: {exc}"
    command = ["vnx", "migrate", "--relocate-legacy", "--legacy-path", str(local), "--project-id", pid,
               "--project-dir", str(root), "--assume-owner", "own store of this project"]
    return "FAIL", f"{head}; end it with: {shlex.join(command)}"
