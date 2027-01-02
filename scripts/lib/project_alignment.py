"""Compare the skills and permission rules of a project with the release its pin names (ADR-125, decisions 3 to 6). Read only.

The list in the pinned release says which names are canon (``shipped``) or a leftover (``retired``). A name on neither
list belongs to the project and is never opened, so a link behind it does not matter. What cannot be read is
``unmeasured``, never ``equal``. An item holds names only: no content, absolute path or exception text. A permission
rule is named by its list and position (from 0), never by its text.
"""
from __future__ import annotations

import json
import os
import stat
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Iterable, Iterator, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

import pinned_engine
import project_harnesses
import vnx_paths

SURFACE_PATH = "templates/release_surface.json"
SCHEMA = "release_surface/1"
FOLDERS = {"claude": ".claude/skills", "codex": ".agents/skills", "gemini": ".gemini/skills"}
REGISTRY, README = "skills.yaml", "README.md"
EQUAL, DIFFERS, MISSING, RETIRED = "equal", "differs", "missing", "retired"
PROJECT_OWNED, UNDECLARED, UNMEASURED = "project_owned", "undeclared_folder", "unmeasured"
DEVIATIONS = (MISSING, DIFFERS, RETIRED)
STATES = (EQUAL, *DEVIATIONS, PROJECT_OWNED, UNDECLARED, UNMEASURED)
SETTINGS, TEMPLATE = ".claude/settings.json", "templates/settings_vnx_keys.json.tmpl"
RULE_LISTS = ("allow", "deny")
_CHUNK = 1 << 16
Rules = dict[str, tuple[str, ...]]  # per name in RULE_LISTS


@dataclass(frozen=True)
class Item:
    folder: str  # relative to the checkout; "." for what holds for the whole project
    name: str
    state: str  # one of STATES
    kind: Optional[str] = None  # the kind of the error, for UNMEASURED only


@dataclass(frozen=True)
class Permissions:
    shipped: Rules  # in the order of the template, so that a position counts in that file
    retired: Rules


@dataclass(frozen=True)
class Surface:
    shipped: frozenset[str]  # each list holds the names of its skills, and each file as ``skill/path``
    retired: frozenset[str]
    permissions: Optional[Permissions] = None  # None: the list of this release has no rules


class Unreadable(Exception):
    """Something could not be measured; ``str(exc)`` is the kind of the error and nothing else."""


@contextmanager
def _error_as_kind() -> Iterator[None]:
    try:
        yield
    except (OSError, RuntimeError, ValueError, pinned_engine.PinnedEngineRefused) as exc:
        raise Unreadable(type(exc).__name__) from exc


def _labels(skills: list[str], files: dict[str, list[str]]) -> frozenset[str]:
    """The names of ``skills`` and ``files`` as one list; ValueError on another shape or a path that leaves its folder."""
    if not all(isinstance(names, list) for names in (skills, *files.values())) or any("/" in n for n in (*skills, *files)):
        raise ValueError("not a list of names")
    labels = frozenset([*skills, *(name + "/" + path for name, paths in files.items() for path in paths)])
    if any({"", ".", ".."} & set(label.split("/")) or "\\" in label or "\0" in label for label in labels):
        raise ValueError("not a relative path")
    return labels


def parse_rules(data: dict) -> Rules:
    """The ``allow`` and ``deny`` rules of ``data``; ValueError on another shape or a rule with a placeholder."""
    if not isinstance(data, dict) or not all(isinstance(data.get(name), list) for name in RULE_LISTS):
        raise ValueError("permissions: not an allow and a deny list")
    rules = {name: tuple(data[name]) for name in RULE_LISTS}
    if not all(isinstance(rule, str) and rule and "{{" not in rule for listed in rules.values() for rule in listed):
        raise ValueError("permissions: a rule is empty, not text or holds a placeholder")
    return rules


def _permissions(data: dict) -> Permissions:
    permissions = Permissions(parse_rules(data["shipped"]), parse_rules(data["retired"]))
    shipped, retired = permissions.shipped, permissions.retired
    if not any(shipped.values()) or any(set(shipped[name]) & set(retired[name]) for name in RULE_LISTS):
        raise ValueError("no rule to compare with, or a rule on both lists")
    return permissions


def parse_surface(text: str) -> Surface:
    """The skills and rules in the text of a release list. Raises :class:`Unreadable`; a key it does not know is ignored."""
    try:
        data = json.loads(text)
        if data.get("schema") != SCHEMA:
            raise Unreadable("UnknownSchema")
        shipped, retired = data["skills"]["shipped"], data["skills"]["retired"]
        rules = _permissions(data["permissions"]) if "permissions" in data else None
        surface = Surface(_labels(list(shipped), shipped), _labels(retired["skills"], retired["files"]), rules)
        if not shipped or not all(shipped.values()) or surface.shipped & surface.retired:
            raise ValueError("nothing to compare with, or a name on both lists")
        return surface
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
        raise Unreadable("MalformedReleaseList") from exc


def _inside(path: Path, tree: Path) -> Path:
    """The real path of ``path``, which must exist and lie in ``tree``."""
    with _error_as_kind():
        if (real := path.resolve(strict=True)).is_relative_to(tree):
            return real
    raise Unreadable("SymlinkLeavesTree")


def _open(path: Path, tree: Path) -> BinaryIO:
    with _error_as_kind():
        real = _inside(path, tree)
        if not stat.S_ISREG(real.stat().st_mode):  # opening a pipe would wait for ever
            raise Unreadable("NotAFile")
        return real.open("rb")


def _same_bytes(path: Path, checkout: Path, shipped: Path, engine: Path) -> bool:
    with _open(path, checkout) as mine, _open(shipped, engine) as canon, _error_as_kind():
        while chunk := mine.read(_CHUNK):
            if chunk != canon.read(_CHUNK):
                return False
        return not canon.read(1)


def _contents(folder: Path, checkout: Path, listed: Iterable[str]) -> tuple[set[str], dict[str, str]]:
    """What is in a skills folder, and the kind of the error per folder that cannot be listed. It enters only a folder
    that holds a listed path, so any other folder is one entry and a link cannot loop."""
    found, broken = set(), {}
    parents = {path[:end + 1] for path in listed for end, char in enumerate(path) if char == "/"}
    for rel in ["", *sorted(parents)]:  # a folder comes before what is in it
        if rel and rel[:-1] not in found:
            continue
        if rel[:-1] not in listed:
            found.discard(rel[:-1])
        try:
            with _error_as_kind():
                found.update(rel + name for name in os.listdir(_inside(folder / rel, checkout)))
        except Unreadable as exc:
            broken[rel] = str(exc)
    return found, broken


def _folder(checkout: Path, engine: Path, harness: str, declared: bool, surface: Surface) -> list[Item]:
    """The items of one skills folder: each shipped skill, and each file or name that has its own state. A file that
    cannot be read is its own item; its skill then has a state only when another file settles it (``differs``)."""
    folder, shipped = FOLDERS[harness], surface.shipped
    try:
        (checkout / folder).lstat()
        found, broken = _contents(checkout / folder, checkout, shipped | surface.retired if declared else ())
    except OSError as exc:  # a folder that is not there holds nothing
        found, broken = set(), {} if isinstance(exc, FileNotFoundError) else {"": type(exc).__name__}
    if "" in broken:
        return [Item(folder, ".", UNMEASURED, broken[""])]
    if not declared:
        return [Item(folder, harness, UNDECLARED)] if found & shipped else []
    items = [Item(folder, REGISTRY, EQUAL if REGISTRY in found else MISSING)]  # the project's own text: presence only
    for skill in sorted(label for label in shipped if "/" not in label):
        files = {label for label in shipped if label.startswith(skill + "/")}
        differs = any(not path.startswith(tuple(broken)) for path in files - found)
        for path in sorted(files & found):
            try:
                differs |= not _same_bytes(checkout / folder / path, checkout, engine / "skills" / path, engine)
            except Unreadable as exc:
                broken[path] = str(exc)
        if skill not in found or differs or not any(path.startswith(skill + "/") for path in broken):
            items.append(Item(folder, skill, MISSING if skill not in found else DIFFERS if differs else EQUAL))
    items += [Item(folder, path.rstrip("/"), UNMEASURED, kind) for path, kind in broken.items()]
    return items + [Item(folder, path, RETIRED if path in surface.retired else PROJECT_OWNED)
                    for path in sorted(found - shipped - {REGISTRY, README})]


def _project_rules(checkout: Path) -> Rules:
    """The rules in the settings of the checkout; none when there is no such file. Raises :class:`Unreadable`."""
    with _error_as_kind():
        try:
            (checkout / SETTINGS).lstat()
        except FileNotFoundError:
            return {name: () for name in RULE_LISTS}
        with _open(checkout / SETTINGS, checkout) as handle:
            data = json.loads(handle.read().decode("utf-8"))
    permissions = data.get("permissions", {}) if isinstance(data, dict) else None
    if not isinstance(permissions, dict):
        raise Unreadable("UnexpectedShape")
    rules = {name: permissions.get(name, []) for name in RULE_LISTS}
    if not all(isinstance(listed, list) and all(isinstance(rule, str) for rule in listed) for listed in rules.values()):
        raise Unreadable("UnexpectedShape")
    return {name: tuple(listed) for name, listed in rules.items()}


def _rules(checkout: Path, release: Optional[Permissions]) -> list[Item]:
    """The items of the permission rules: each shipped rule, then each other rule of the project, per list."""
    try:
        if release is None:
            raise Unreadable("NoPermissionList")
        mine = _project_rules(checkout)
    except Unreadable as exc:
        return [Item(SETTINGS, "permissions", UNMEASURED, str(exc))]
    items = []
    for name in RULE_LISTS:
        for position, rule in enumerate(release.shipped[name]):
            denied = name == "allow" and rule in mine["deny"]  # a project may be stricter than the release
            state = PROJECT_OWNED if denied else EQUAL if rule in mine[name] else MISSING
            items.append(Item(SETTINGS, f"permissions.{name}[{position}] of {TEMPLATE}", state))
        for position, rule in enumerate(mine[name]):
            if rule not in release.shipped[name]:
                state = RETIRED if rule in release.retired[name] else PROJECT_OWNED
                items.append(Item(SETTINGS, f"permissions.{name}[{position}] of {SETTINGS}", state))
    return items


def _release(checkout: Path, declared_home: Path | str) -> tuple[Path, Surface]:
    with _error_as_kind():
        choice = pinned_engine.resolve_engine_for_checkout(checkout, declared_home)
        if choice.source != pinned_engine.SOURCE_PIN:
            raise Unreadable("NoPin")
        engine = choice.engine_root.resolve(strict=True)
        if not (engine / SURFACE_PATH).exists():
            raise Unreadable("NoReleaseList")
        surface = parse_surface((engine / SURFACE_PATH).read_text(encoding="utf-8"))
        if not all((engine / "skills" / label).exists() for label in surface.shipped):
            raise Unreadable("IncompleteRelease")
        return engine, surface


def _harnesses(checkout: Path, state_dir: Optional[Path | str]) -> tuple[str, ...]:
    """The declared harnesses. Without ``state_dir`` the marker of the checkout names the project, before the
    environment does: that one can hold the id of the project the command was started in."""
    with _error_as_kind():
        project_id = "" if state_dir else vnx_paths.project_id_from_state_dir(checkout)
        if not project_id:
            return project_harnesses.declared_in(checkout, str(state_dir) if state_dir else None)
        state = vnx_paths.resolve_project_data_root(project_id, checkout) / "state"
        if vnx_paths.project_id_from_state_dir(state) not in ("", project_id):
            raise Unreadable("StoreOfAnotherProject")
        return project_harnesses.declared(project_id, state)


def check(checkout: Path | str, declared_home: Path | str, state_dir: Optional[Path | str] = None) -> list[Item]:
    """Every item of ``checkout``, or one ``unmeasured`` item when there is nothing to compare with. ``declared_home``
    is the running engine, ``state_dir`` the store of the project when the caller already resolved it (``bin/vnx``)."""
    root, subject = Path(checkout).expanduser().resolve(), "checkout"
    try:
        _inside(root, root)
        subject = "release"
        engine, surface = _release(root, declared_home)
        subject = project_harnesses.KEY
        declared = _harnesses(root, state_dir)
    except Unreadable as exc:
        return [Item(".", subject, UNMEASURED, str(exc))]
    skills = [item for harness in FOLDERS for item in _folder(root, engine, harness, harness in declared, surface)]
    return skills + _rules(root, surface.permissions)


def exit_code(items: list[Item]) -> int:
    """0 aligned, 1 a deviation, 2 something unmeasured, also beside a deviation; no item at all is no measurement."""
    states = {item.state for item in items}
    return 2 if not items or UNMEASURED in states else int(bool(states & set(DEVIATIONS)))
