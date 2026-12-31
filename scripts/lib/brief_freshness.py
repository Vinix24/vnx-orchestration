"""Is the brief of a staged dispatch still about the code on main? (ADR-130, decision 11).

Fail-closed: None only when all that is needed was read. A reason holds a path or a predecessor, never text or content.
"""
from __future__ import annotations

import ast
import json
import re
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path, PurePosixPath

import deliverable_predecessor_gate as dpg
from dispatch_spec import WRITE_GRANTING_PATH_ACCESS, PathAccess
from machine_limits import Refusal

BRIEF_BASE_MISSING, BRIEF_BASE_UNKNOWN = "brief_base_missing", "brief_base_unknown"
BRIEF_PREDECESSOR_MERGED, BRIEF_PATH_CHANGED = "brief_predecessor_merged", "brief_path_changed"
BRIEF_IMPORT_CHANGED, BRIEF_UNMEASURED = "brief_import_changed", "brief_unmeasured"
FETCH_NOT_RECENT = "fetch_not_recent"

_SHA = re.compile(r"[0-9a-fA-F]{40}")
_OPENING, _CLOSING = "`'\"([{<*", "`'\")]}>*.,;:!?"


class _Unmeasured(Exception):
    """Carries what could not be read (a path or a source name) to ``assess``."""


def _git(repo_root: Path, *args: str, ok: tuple = (0,)) -> tuple:
    """(return code, stdout bytes); any code outside ``ok`` is unmeasured."""
    done = subprocess.run(["git", "-C", str(repo_root), *args], capture_output=True, stdin=subprocess.DEVNULL, timeout=60)
    if done.returncode not in ok:
        raise _Unmeasured(f"git {args[0]}")
    return done.returncode, done.stdout


def _listed(repo_root: Path, *args: str) -> list:
    return [n.decode("utf-8", "surrogateescape") for n in _git(repo_root, *args)[1].split(b"\0") if n]


def fetch_main(repo_root: Path) -> "str | Refusal":
    """One fetch of main (explicit refspec: origin/main never stays old), then its commit, else fetch_not_recent."""
    try:
        subprocess.run(["git", "-C", str(repo_root), "fetch", "origin", "+refs/heads/main:refs/remotes/origin/main"], check=True,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=90)
        sha = _git(repo_root, "rev-parse", "--verify", "refs/remotes/origin/main^{commit}")[1].decode().strip()
    except (OSError, ValueError, subprocess.SubprocessError, _Unmeasured) as exc:
        return Refusal(FETCH_NOT_RECENT, f"git fetch origin main: {type(exc).__name__}")
    return sha if _SHA.fullmatch(sha) else Refusal(FETCH_NOT_RECENT, "origin/main is not a commit")


def _merged_after(receipt: dict, repo_root: Path, base: str, name: str) -> bool:
    """By the merge commit; a receipt without one (backfill) by ``merged_at`` against the commit date."""
    sha = receipt.get("merge_sha")
    if isinstance(sha, str) and _SHA.fullmatch(sha):
        return _git(repo_root, "merge-base", "--is-ancestor", sha, base, ok=(0, 1))[0] == 1
    try:
        merged = datetime.fromisoformat(str(receipt.get("merged_at")).replace("Z", "+00:00"))
        written = datetime.fromisoformat(_git(repo_root, "show", "-s", "--format=%cI", base)[1].decode().strip())
        return merged > written
    except (ValueError, TypeError):
        raise _Unmeasured(name) from None


def _predecessor(spec: dict, repo_root: Path, state_dir: Path, project_id: str, base: str) -> "str | None":
    database = state_dir / "runtime_coordination.db"
    if not database.is_file():
        raise _Unmeasured(database.name)
    for edge in dpg.read_edges(database, project_id, dpg.deliverable_of(spec["dispatch_id"])):
        if edge.kind == "soft":
            continue
        branch, numbers = f"dispatch/{edge.predecessor}", dpg.parse_pr_list(edge.pr_list) or ()
        with open(state_dir / "t0_receipts.ndjson", "rb") as handle:
            lines = [line for line in handle if b"pr_merged" in line and line.endswith(b"\n")]  # not mid-append
        for record in map(json.loads, lines):  # a broken candidate line may be the one: ValueError, unmeasured
            wanted = ("pr_merged", "merged", project_id)
            if not isinstance(record, dict) or tuple(map(record.get, ("event_type", "conclusion", "project_id"))) != wanted:
                continue
            did, head = record.get("dispatch_id"), record.get("branch")
            own = head == branch and isinstance(did, str) and dpg.deliverable_of(did) == edge.predecessor
            part = record.get("pr_number") in numbers and isinstance(head, str) and dpg.deliverable_of(head) == branch
            if (own or part) and _merged_after(record, repo_root, base, edge.predecessor):
                return edge.predecessor
    return None


def _dispatch_paths(spec: dict) -> list:
    """(path without a trailing slash, grants a write) per entry of the spec."""
    entries = spec.get("dispatch_paths")
    if not isinstance(entries, list):
        raise _Unmeasured("dispatch_paths")
    out = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str) or not entry["path"]:
            raise _Unmeasured("dispatch_paths")
        access = PathAccess(entry.get("access", PathAccess.READ_WRITE.value))
        out.append((str(PurePosixPath(entry["path"])), access in WRITE_GRANTING_PATH_ACCESS))
    return out


def _covered(entries: list, name: str) -> bool:
    return any(path == "." or name == path or name.startswith(path + "/") for path in entries)


def _word(raw: str) -> str:
    """A word of the brief without its quotes, brackets and closing punctuation."""
    return raw.lstrip(_OPENING).rstrip(_CLOSING)


def _named(instruction: str, repo_root: Path, *listings: list) -> set:
    """The files the brief names: per listing (one commit each) by path, or by a bare name that is unique there.

    A word is tried whole and as each of its parts between colons (``ref:path``, ``path::name``, ``path:1,2``).
    A path also counts inside a call, before ``'s``, and behind ``./`` or the path of this checkout.
    """
    words = {_word(part) for raw in re.split(r"\s+|\]\(", instruction) for part in (raw, *_word(raw).split(":"))}
    for run in re.findall(r"[\w./@+-]*/[\w./@+-]+", instruction):  # a path inside a call, before 's, from ./ or the checkout
        words.add(run.rstrip(".").removeprefix(f"{repo_root}/").removeprefix("./"))
    named: set = set()
    for tracked in listings:
        by_name: dict = {}
        for path in tracked:
            by_name.setdefault(PurePosixPath(path).name, []).append(path)
        named |= {by_name[word][0] for word in words if "/" not in word and len(by_name.get(word, ())) == 1}
        named |= {word for word in words if "/" in word} & set(tracked)
    return named


def _changed_path(spec: dict, repo_root: Path, changed: list, tracked: list, on_main: list) -> "str | None":
    entries = [path for path, _ in _dispatch_paths(spec)]
    hit = next((name for name in changed if _covered(entries, name)), None)
    if hit:
        return hit
    source = spec.get("instruction_file")
    if not isinstance(source, str) or not source:
        raise _Unmeasured("instruction_file")
    return next(filter(_named(Path(source).read_text(encoding="utf-8"), repo_root, tracked, on_main).__contains__, changed), None)


def _module_files(roots: tuple, module: str) -> set:
    return {f"{root.joinpath(*module.split('.'))}{end}" for root in roots for end in (".py", "/__init__.py")}


def _package_files(roots: tuple, module: str) -> set:
    """The ``__init__.py`` of every package on the way to a module: Python runs each of them first."""
    parts = module.split(".")
    return {str(root.joinpath(*parts[:depth], "__init__.py")) for root in roots for depth in range(1, len(parts))}


def _elsewhere(module: str, tracked: set) -> set:
    """Every tracked file in another folder that may be the module; none for a standard library name."""
    if module.split(".")[0] in sys.stdlib_module_names:
        return set()
    stem = module.replace(".", "/")
    ends = (f"/{stem}.py", f"/{stem}/__init__.py")
    names = {name for name in tracked if name.endswith(ends)}
    roots = tuple(PurePosixPath(name[:-len(end)]) for name in names for end in ends if name.endswith(end))
    return names | _package_files(roots, module)


def _imported_files(source: bytes, path: str, tracked: set) -> set:
    """The files the direct imports of one Python file may be.

    A relative import: at its own place only. An absolute one: beside the file, in ``scripts/lib/``, ``scripts/``
    or the root; when none of those holds it (``tracked``, the base commit), in any folder.
    The ``__init__.py`` of the package that the dots name, and of every package on the way to a module, counts too.
    """
    here, found = PurePosixPath(path).parent, set()
    places = (here, PurePosixPath("scripts/lib"), PurePosixPath("scripts"), PurePosixPath("."))
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        absolute, roots, groups = True, places, [(alias.name,) for alias in node.names]
        if isinstance(node, ast.ImportFrom):
            if node.level:
                absolute, roots = False, ([here, *here.parents][min(node.level - 1, len(here.parents))],)
                found.add(str(roots[0] / "__init__.py"))  # the package that the dots name
            if node.module:  # ``from x import y``: y may be a module of x, or a name in x
                groups = [(f"{node.module}.{alias.name}", node.module) for alias in node.names]
        for group in groups:
            candidates = set().union(*(_module_files(roots, module) for module in group))
            found |= candidates.union(*(_package_files(roots, module) for module in group))
            if absolute and not candidates & tracked:
                found.update(*(_elsewhere(module, tracked) for module in group))
    return found


def _changed_import(spec: dict, repo_root: Path, base: str, changed: list, tracked: list) -> "str | None":
    writes = [path for path, write in _dispatch_paths(spec) if write]
    unreadable, at_base = None, set(tracked)
    for path in tracked:
        if not path.endswith(".py") or not _covered(writes, path):
            continue
        try:
            imported = _imported_files(_git(repo_root, "show", f"{base}:{path}")[1], path, at_base)
        except (SyntaxError, ValueError, RecursionError):
            unreadable = unreadable or path
            continue
        hit = next((name for name in changed if name != path and name in imported), None)
        if hit:
            return hit
    if unreadable:
        raise _Unmeasured(unreadable)
    return None


def _judge(spec_file: Path, repo_root: Path, state_dir: Path, project_id: str, main_sha: str) -> "str | None":
    spec = json.loads(spec_file.read_text(encoding="utf-8"))
    if not (isinstance(spec, dict) and spec.get("project_id") == project_id
            and isinstance(spec.get("dispatch_id"), str) and spec["dispatch_id"]):
        raise _Unmeasured(spec_file.name)
    base = spec.get("brief_base_sha")
    if not isinstance(base, str) or not _SHA.fullmatch(base):
        return BRIEF_BASE_MISSING
    if base == main_sha:
        return None
    if not _SHA.fullmatch(main_sha):
        raise _Unmeasured("main_sha")
    _git(repo_root, "cat-file", "-e", f"{main_sha}^{{commit}}")
    if _git(repo_root, "cat-file", "-e", f"{base}^{{commit}}", ok=(0, 1, 128))[0] != 0:
        return BRIEF_BASE_UNKNOWN
    if _git(repo_root, "merge-base", "--is-ancestor", base, main_sha, ok=(0, 1))[0] != 0:
        return BRIEF_BASE_UNKNOWN
    changed = [n for n in _listed(repo_root, "diff", "--name-only", "-z", "--no-renames", base, main_sha)
               if not n.startswith("changelog.d/")]
    tracked = _listed(repo_root, "ls-tree", "-r", "--name-only", "-z", base)
    checks = (
        (BRIEF_PREDECESSOR_MERGED, lambda: _predecessor(spec, repo_root, state_dir, project_id, base)),
        (BRIEF_PATH_CHANGED, lambda: _changed_path(spec, repo_root, changed, tracked,
                                                  _listed(repo_root, "ls-tree", "-r", "--name-only", "-z", main_sha))),
        (BRIEF_IMPORT_CHANGED, lambda: _changed_import(spec, repo_root, base, changed, tracked)),
    )
    unmeasured = None
    for reason, check in checks:  # a check that cannot be read never hides a later proven reason
        try:
            hit = check()
        except (_Unmeasured, OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
            unmeasured = unmeasured or exc
            continue
        if hit:
            return f"{reason}: {hit}"
    if unmeasured:
        raise unmeasured
    return None


def assess(spec_file: Path, repo_root: Path, state_dir: Path, project_id: str, main_sha: str) -> "str | None":
    """Why the brief is stale, or None. Never raises on input."""
    try:
        return _judge(Path(spec_file), Path(repo_root), Path(state_dir), project_id, main_sha)
    except _Unmeasured as exc:
        return f"{BRIEF_UNMEASURED}: {exc}"
    except Exception as exc:  # vnx-silent-except: returned as brief_unmeasured, which is stale, never fresh
        return f"{BRIEF_UNMEASURED}: {type(exc).__name__}"
