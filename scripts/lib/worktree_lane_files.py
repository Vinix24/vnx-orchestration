"""What a removal must take out of a tree first: the untracked and ignored lane files
(``.vnx/report``, ``.vnx/pr``; measure, archive, take out, put back) and the untracked internal
symlinks elsewhere (measure, take out, put back; never archived, their target never touched)."""

from __future__ import annotations

import hashlib
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ci"))
from pre_push_check import RECORD_IGNORED  # noqa: E402

import vnx_paths  # noqa: E402
from worktree_inventory import is_internal_symlink  # noqa: E402
from nested_repository import IGNORE_NESTED, find_nested_repository


def _read(path: Path) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"{path} is not a regular file")
        return fh.read()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class LaneUnmeasurable(Exception):
    """git or a file read failed, so which lane files a removal would delete is unknown."""


def _git_names(wt: Path, args: list[str]) -> list[bytes]:
    try:
        proc = subprocess.run(["git", *args], cwd=str(wt), capture_output=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LaneUnmeasurable(f"git {args[0]}: {type(exc).__name__}: {exc}") from exc
    if proc.returncode != 0:
        raise LaneUnmeasurable(f"git {args[0]} exit {proc.returncode}: {os.fsdecode(proc.stderr)[:300]}")
    return [record for record in proc.stdout.split(b"\0") if record]


def _ignored(wt: Path) -> dict[str, str]:
    """The ignored regular files directly in the lane directories; git status does not list them."""
    files: dict[str, str] = {}
    args = ["ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--", *RECORD_IGNORED]
    for name in map(os.fsdecode, _git_names(wt, args)):
        if os.path.dirname(name) not in RECORD_IGNORED:
            continue
        try:
            if stat.S_ISREG((wt / name).lstat().st_mode):
                files[name] = _sha(_read(wt / name))
        except OSError as exc:
            raise LaneUnmeasurable(f"{name}: {type(exc).__name__}: {exc}") from exc
    return files


def _link_text(path: Path) -> str:
    try:
        return os.readlink(path)
    except OSError as exc:
        raise LaneUnmeasurable(f"{path}: {type(exc).__name__}: {exc}") from exc


def measure(wt: Path, repo_root: Path) -> dict[str, str] | None:
    """``{path: sha256}`` of the untracked and ignored lane files, plus ``{path: link text}`` of
    the untracked internal symlinks outside the lane directories, when nothing else is changed;
    ``None`` for any other change. Raises ``LaneUnmeasurable`` when git or a read fails."""
    if find_nested_repository(wt) is not None:  # its changes are not listed: "other change"
        return None
    files: dict[str, str] = {}
    for record in _git_names(wt, ["status", "--porcelain", "-z", "--untracked-files=all", IGNORE_NESTED]):
        name = os.fsdecode(record[3:])
        if not record.startswith(b"?? "):
            return None
        if os.path.dirname(name) not in RECORD_IGNORED:
            if not is_internal_symlink(wt / name, repo_root):
                return None
            files[name] = _link_text(wt / name)
            continue
        try:
            files[name] = _sha(_read(wt / name))
        except OSError:  # vnx-silent-except: a symlink or unreadable untracked entry is "other change", the tree is dirty
            return None
    return {**files, **_ignored(wt)}


def _late_refusal(wt: Path) -> str:
    """``""`` only when git lists nothing untracked or ignored (no exclude rules) in the lane directories."""
    try:
        names = _git_names(wt, ["ls-files", "-z", "--others", "--", *RECORD_IGNORED])
    except LaneUnmeasurable as exc:
        return f"lane files not measurable before the removal: {exc}"
    return f"{os.fsdecode(names[0])} appeared after the archive" if names else ""


def _in_unified_reports(data_root: Path, data: bytes) -> bool:
    for folder, _dirs, names in os.walk(data_root / "unified_reports"):
        for path in (Path(folder) / name for name in names):
            try:
                if path.lstat().st_size == len(data) and _read(path) == data:
                    return True
            except OSError:  # vnx-silent-except: an unreadable candidate is no match, the file is archived
                continue
    return False


def _store(base: Path, rel: str, data: bytes) -> str:
    """Write *data* to ``base/rel`` without ever replacing a file; ``""`` once read back equal."""
    dest = base / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    if os.path.realpath(dest.parent) != str(dest.parent):
        return f"lane_archive_failed: {dest.parent} resolves through a symlink"
    fd, tmp = tempfile.mkstemp(dir=dest.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.link(tmp, dest)  # atomic, and fails when dest exists
    except FileExistsError:
        if dest.is_symlink() or not dest.is_file() or _read(dest) != data:
            return f"lane_archive_conflict: {dest} already exists with other bytes"
    finally:
        os.unlink(tmp)
    return "" if _read(dest) == data else f"lane_archive_failed: {dest} does not read back equal"


class LaneFiles:
    """What the evidence saw in one tree: lane files by sha256, internal symlinks by link text."""

    def __init__(self, wt: Path, seen: dict[str, str], repo_root: Path) -> None:
        self.wt, self.repo_root, self._seen, self._saved = Path(wt), Path(repo_root), dict(seen), {}
        # measure() records files only inside the lane directories and links only outside them
        self.files = {rel: v for rel, v in seen.items() if os.path.dirname(rel) in RECORD_IGNORED}
        self.links = {rel: v for rel, v in seen.items() if rel not in self.files}
        self.folder: Path | None = None  # the archive folder, once a file of this tree is in it

    def proof(self) -> str:
        try:
            same = measure(self.wt, self.repo_root) == self._seen
        except LaneUnmeasurable as exc:
            return f"lane files not measurable: {exc}"
        return "" if same else "changes are no longer exactly the evaluated lane files and symlinks"

    def archive(self, repo_root: Path, data_dir: Path | None = None) -> str:
        """``""`` once every file is in the archive or in ``unified_reports``; else the named refusal.
        The data root is *data_dir* when given, else the ambient one of *repo_root*."""
        try:
            data_root = _data_root(repo_root, data_dir)
            base = data_root / "salvage" / "lane-files" / self.wt.name
            for rel, sha in self.files.items():
                data = _read(self.wt / rel)
                if _sha(data) != sha:
                    return f"dirty: {rel} changed after the evaluation"
                self._saved[rel] = data
                if _in_unified_reports(data_root, data):
                    continue
                problem = _store(base, rel, data)
                if problem:
                    return problem
                self.folder = base
        except Exception as exc:  # any failure to preserve is a refusal
            return f"lane_archive_failed: {type(exc).__name__}: {exc}"
        return ""

    def remove(self, git_remove: Callable[[], "tuple[bool, str]"]) -> "tuple[bool, str]":
        """Take the archived files and the links out, run *git_remove* only if the lane directories
        then measure empty; put them back unless it succeeded."""
        taken: list[str] = []
        ok, detail = False, ""
        try:
            for rel, data in self._saved.items():
                if _read(self.wt / rel) != data:
                    return False, f"{rel} changed after it was archived"
                os.unlink(self.wt / rel)
                taken.append(rel)
            for rel, text in self.links.items():
                if os.readlink(self.wt / rel) != text:  # raises when it is no longer a link
                    return False, f"{rel} changed after the evaluation"
                os.unlink(self.wt / rel)  # the link itself, never its target
                taken.append(rel)
            detail = _late_refusal(self.wt)  # last step before git: it deletes ignored files
            if not detail:
                ok, detail = git_remove()
        except OSError as exc:
            detail = f"{type(exc).__name__}: {exc}"
        finally:
            for rel in [] if ok else taken:
                detail += self._put_back(rel)
        return ok, detail

    def _put_back(self, rel: str) -> str:
        try:
            (self.wt / rel).parent.mkdir(parents=True, exist_ok=True)
            if rel in self.links:
                os.symlink(self.links[rel], self.wt / rel)
            else:
                with open(self.wt / rel, "xb") as fh:
                    fh.write(self._saved[rel])
        except OSError as exc:
            kept = f"it pointed to {self.links[rel]}" if rel in self.links else "its bytes are in the archive or unified_reports"
            return f"; {rel} not put back ({exc}), {kept}"
        return ""


def _data_root(repo_root: Path, data_dir: Path | None) -> Path:
    root = Path(data_dir).expanduser() if data_dir is not None else vnx_paths.resolve_data_root(repo_root)
    return root.resolve()


def _lane_entries(wt: Path) -> list[str]:
    """Every name directly in the lane directories, whatever its type. No git call."""
    names: list[str] = []
    for lane_dir in RECORD_IGNORED:
        try:
            entries = os.listdir(wt / lane_dir)
        except FileNotFoundError:  # vnx-silent-except: no such lane directory, so it holds nothing to lose
            continue
        if entries and os.path.realpath(wt / lane_dir) != os.path.join(os.path.realpath(wt), lane_dir):
            raise LaneUnmeasurable(f"{lane_dir} is reached through a symlink")
        names += [f"{lane_dir}/{entry}" for entry in entries]
    return names


def _unsaved(wt: Path, entries: list[str], data_root: Path) -> dict[str, str]:
    """``{path: sha256}`` of the *entries* whose bytes are neither in ``unified_reports`` nor in HEAD.
    git is asked only when something is left. A symlink, or a file inside a folder, that git lists
    raises ``LaneUnmeasurable``: it is not archived, so the tree that holds it must stay."""
    files: dict[str, str] = {}
    saved: set[str] = set()
    for rel in entries:
        if stat.S_ISREG((wt / rel).lstat().st_mode):
            data = _read(wt / rel)
            if _in_unified_reports(data_root, data):
                saved.add(rel)
            else:
                files[rel] = _sha(data)
    if len(saved) == len(entries):
        return {}
    unsaved: dict[str, str] = {}
    args = ["status", "--porcelain", "-z", "--no-renames", "--untracked-files=all", "--ignored",
            IGNORE_NESTED, "--", *RECORD_IGNORED]
    for name in (os.fsdecode(record[3:]) for record in _git_names(wt, args)):
        if name in saved or not os.path.lexists(wt / name):
            continue
        if name not in files:
            raise LaneUnmeasurable(f"{name} is not a regular file directly in a lane directory")
        unsaved[name] = files[name]
    return unsaved


def archive_before_teardown(wt: Path, repo_root: Path, data_dir: Path | None = None) -> "tuple[str, Path | None]":
    """Archive what a forced removal or a reset of *wt* would delete from the lane directories.

    ``(refusal, folder)``: a non-empty *refusal* means the tree must stay; *folder* is the archive
    folder when a file of this tree is in it. Unlike ``measure`` it does not look at changes
    elsewhere in the tree. Never raises."""
    try:
        entries = _lane_entries(wt)
        if not entries:
            return "", None
        lane = LaneFiles(wt, _unsaved(wt, entries, _data_root(repo_root, data_dir)), repo_root)
    except Exception as exc:  # any failure to measure is a refusal
        return f"lane files not measurable: {type(exc).__name__}: {exc}", None
    return lane.archive(repo_root, data_dir), lane.folder
