"""Compare the skills, permission rules and hooks of a project with the release its pin names (ADR-125, decisions 3 to 6). Read only.

The list in the pinned release says which names are canon (``shipped``) or a leftover (``retired``). A name on neither
list belongs to the project and is never opened, so a link behind it does not matter. What cannot be read is
``unmeasured``, never ``equal``. An item holds names only: no content, absolute path or exception text. A permission
rule is named by its list and position (from 0), never by its text; a hook by its event and the names of its scripts.
"""
from __future__ import annotations

import io
import json
import os
import re
import stat
import sys
from contextlib import contextmanager, redirect_stderr
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Iterable, Iterator, NamedTuple, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.append(str(Path(__file__).resolve().parents[1]))  # behind scripts/lib, which wins on a shared name

import pinned_engine
import project_harnesses
import vnx_paths
import vnx_settings_merge as settings_merge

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
COPIES, COPIED = ".claude/hooks", "copied"  # the folder of the copied scripts, and the word that is the event of one
# A script in a command of the template. The braces are escaped, so install.sh does not see its own placeholder here.
_TEMPLATE_SCRIPT = re.compile(r"(?:\{\{(?:VNX_HOME|PROJECT_ROOT)\}\}|\$\{VNX_HOME\})/([\w./-]+)")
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


class Hook(NamedTuple):
    event: str  # COPIED for a script that is copied into the project
    matcher: str
    scripts: tuple[str, ...]  # sorted, relative to the engine; a copied script is relative to the checkout


@dataclass(frozen=True)
class Hooks:
    shipped: frozenset[Hook]
    retired: frozenset[Hook]


@dataclass(frozen=True)
class Surface:
    shipped: frozenset[str]  # each list holds the names of its skills, and each file as ``skill/path``
    retired: frozenset[str]
    permissions: Optional[Permissions] = None  # None: the list of this release has no rules
    hooks: Optional[Hooks] = None  # None: it has no hooks


class Unreadable(Exception):
    """Something could not be measured; ``str(exc)`` is the kind of the error and nothing else."""


@contextmanager
def _error_as_kind() -> Iterator[None]:
    try:
        yield
    except (OSError, RuntimeError, ValueError, pinned_engine.PinnedEngineRefused) as exc:
        raise Unreadable(type(exc).__name__) from exc


def _leaves_its_folder(path: str) -> bool:
    return bool({"", ".", ".."} & set(path.split("/"))) or "\\" in path or "\0" in path


def _labels(skills: list[str], files: dict[str, list[str]]) -> frozenset[str]:
    """The names of ``skills`` and ``files`` as one list; ValueError on another shape or a path that leaves its folder."""
    if not all(isinstance(names, list) for names in (skills, *files.values())) or any("/" in n for n in (*skills, *files)):
        raise ValueError("not a list of names")
    labels = frozenset([*skills, *(name + "/" + path for name, paths in files.items() for path in paths)])
    if any(_leaves_its_folder(label) for label in labels):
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


def handlers(hooks: object) -> list[tuple[str, str, dict]]:
    """The event, matcher and handler of each hook in a settings file. :class:`Unreadable` on another shape."""
    if settings_merge._hooks_shape_error(hooks) or not all(
            isinstance(group, dict) and isinstance(group.get("matcher", ""), str)
            for groups in hooks.values() for group in groups):
        raise Unreadable("UnexpectedShape")
    return [(event, group.get("matcher", ""), handler)
            for event, groups in hooks.items() for group in groups for handler in group.get("hooks") or []]


def _command(handler: dict) -> str:
    """The command as it is compared; empty for a handler that runs none."""
    command = handler.get("command") if handler.get("type", "command") == "command" else None
    return settings_merge._normalise_command(command) if isinstance(command, str) else ""


def template_hooks(template: object) -> list[Hook]:
    """The hooks of the settings template before it is rendered, in its order. ValueError when one cannot be listed."""
    found = handlers(template.get("hooks") if isinstance(template, dict) else None)
    hooks = [Hook(event, matcher, tuple(sorted(set(_TEMPLATE_SCRIPT.findall(_command(handler))))))
             for event, matcher, handler in found]
    if not hooks or len(set(hooks)) != len(hooks) or not all(
            hook.scripts and not any(map(_leaves_its_folder, hook.scripts)) for hook in hooks):
        raise ValueError("hooks: none, one that names no script of the engine, or the same one twice")
    return hooks


def _listed_hooks(data: dict) -> frozenset[Hook]:
    rows = [(event, row["matcher"], row["scripts"]) for event, listed in data["events"].items() for row in listed]
    if not isinstance(data["copied"], list) or any(event in ("", COPIED) for event, _, _ in rows):
        raise ValueError("hooks: not a list of copied scripts, or an event without a name")
    rows += [(COPIED, "", [path]) for path in data["copied"]]
    for event, matcher, scripts in rows:
        if not isinstance(matcher, str) or not isinstance(scripts, list) or not scripts or any(
                _leaves_its_folder(path) or (event == COPIED and os.path.dirname(path) != COPIES) for path in scripts):
            raise ValueError("hooks: an entry of another shape, or a path that leaves its folder")
    return frozenset(Hook(event, matcher, tuple(sorted(scripts))) for event, matcher, scripts in rows)


def _hook_lists(data: dict) -> Hooks:
    hooks = Hooks(_listed_hooks(data["shipped"]), _listed_hooks(data["retired"]))
    if not hooks.shipped or hooks.shipped & hooks.retired:
        raise ValueError("no hook to compare with, or a hook on both lists")
    return hooks


def parse_surface(text: str) -> Surface:
    """The skills, rules and hooks in the text of a release list. Raises :class:`Unreadable`; a key it does not know is ignored."""
    try:
        data = json.loads(text)
        if data.get("schema") != SCHEMA:
            raise Unreadable("UnknownSchema")
        shipped, retired = data["skills"]["shipped"], data["skills"]["retired"]
        rules = _permissions(data["permissions"]) if "permissions" in data else None
        hooks = _hook_lists(data["hooks"]) if "hooks" in data else None
        surface = Surface(_labels(list(shipped), shipped), _labels(retired["skills"], retired["files"]), rules, hooks)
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


def _settings(checkout: Path) -> dict:
    """The settings of the checkout; empty when there is no such file. Raises :class:`Unreadable`."""
    with _error_as_kind():
        try:
            (checkout / SETTINGS).lstat()
        except FileNotFoundError:
            return {}
        with _open(checkout / SETTINGS, checkout) as handle:
            data = json.loads(handle.read().decode("utf-8"))
    if not isinstance(data, dict):
        raise Unreadable("UnexpectedShape")
    return data


def _project_rules(checkout: Path) -> Rules:
    permissions = _settings(checkout).get("permissions", {})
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


def _rendered(engine: Path, home: str, checkout: Path, listed: Hooks) -> dict[Hook, str]:
    """The command of each shipped hook, as ``regen-settings`` of the pinned release writes it in this checkout."""
    with _error_as_kind():
        hooks = template_hooks(json.loads((engine / TEMPLATE).read_text(encoding="utf-8")))
        try:
            with redirect_stderr(io.StringIO()):  # its refusals name paths
                template = settings_merge.load_template(home, str(checkout))
        except SystemExit as exc:
            raise Unreadable("TemplateNotRendered") from exc
    if set(hooks) != {hook for hook in listed.shipped if hook.event != COPIED}:
        raise Unreadable("StaleReleaseList")
    return {hook: _command(handler) for hook, (_, _, handler) in zip(hooks, handlers(template["hooks"]))}


def _names(event: str, handler: dict, hooks: Iterable[Hook]) -> Optional[Hook]:
    """The first of ``hooks`` on this event whose scripts are all in the command of ``handler``."""
    command = _command(handler)
    return next((hook for hook in hooks if hook.event == event and all(
        re.search(rf"(?<![\w.-]){re.escape(script)}(?![\w.-])", command) for script in hook.scripts)), None)


def _judged(mine: list[tuple[str, str, dict]], rendered: dict[Hook, str], listed: Hooks, roots: tuple[str, str]) -> list[Item]:
    """Each shipped hook, then each handler that settled none of them. An old handler beside an equal one is an item of
    its own: it still runs. Only what the merge of ``regen-settings`` would replace can be ``differs`` or ``retired`` there."""
    def item(hook: Hook, state: str) -> Item:
        return Item(SETTINGS, f"{hook.event} {', '.join(map(os.path.basename, hook.scripts))}", state)

    exact = {(hook.event, hook.matcher, command): hook for hook, command in rendered.items()}
    equal = {exact.get((event, matcher, _command(handler))) for event, matcher, handler in mine}
    rest = [row for row in mine if (row[0], row[1], _command(row[2])) not in exact]
    items, settled = [], []
    for hook in rendered:
        close = [] if hook in equal else [row for row in rest if _names(row[0], row[2], [hook])]
        items.append(item(hook, EQUAL if hook in equal else DIFFERS if close else MISSING))
        settled += close
    for event, _, handler in (row for row in rest if row not in settled):
        commands = {command for hook, command in rendered.items() if hook.event == event}
        owned = settings_merge.is_vnx_owned_hook(handler, commands, roots)
        now, old = _names(event, handler, rendered), _names(event, handler, sorted(listed.retired))
        items.append(item(now, DIFFERS) if owned and now else item(old, RETIRED) if owned and old
                     else Item(SETTINGS, "hook", PROJECT_OWNED))
    return items


def _copies(checkout: Path, engine: Path, listed: Hooks) -> list[Item]:
    """The scripts that a release copies into the project, against the file each is a copy of."""
    items = []
    for hook in sorted(hook for hook in listed.shipped | listed.retired if hook.event == COPIED):
        path, name, kind = hook.scripts[0], os.path.basename(hook.scripts[0]), None
        try:
            with _error_as_kind():
                (checkout / path).lstat()
            state = RETIRED
            if hook in listed.shipped:
                same = _same_bytes(checkout / path, checkout, engine / path.removeprefix(".claude/"), engine)
                state = EQUAL if same else DIFFERS
        except Unreadable as exc:
            absent = not os.path.lexists(checkout / path) and str(exc) == "FileNotFoundError"
            state, kind = (MISSING, None) if absent else (UNMEASURED, str(exc))
        if state != MISSING or hook in listed.shipped:
            items.append(Item(COPIES, name, state, kind))
    return items


def _hooks(checkout: Path, engine: Path, home: str, listed: Optional[Hooks]) -> list[Item]:
    """The items of the hooks. A release without the list, or settings that cannot be read, is one ``unmeasured`` item."""
    if listed is None:
        return [Item(SETTINGS, "hooks", UNMEASURED, "NoHookList")]
    copies = _copies(checkout, engine, listed)
    try:
        mine, rendered = handlers(_settings(checkout).get("hooks", {})), _rendered(engine, home, checkout, listed)
    except Unreadable as exc:
        return [Item(SETTINGS, "hooks", UNMEASURED, str(exc)), *copies]
    return _judged(mine, rendered, listed, (str(engine), str(checkout))) + copies


def _release(checkout: Path, declared_home: Path | str) -> tuple[Path, str, Surface]:
    """The real path of the pinned release, its path as ``regen-settings`` writes it, and its lists."""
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
        return engine, str(choice.engine_root), surface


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
        engine, home, surface = _release(root, declared_home)
        subject = project_harnesses.KEY
        declared = _harnesses(root, state_dir)
    except Unreadable as exc:
        return [Item(".", subject, UNMEASURED, str(exc))]
    skills = [item for harness in FOLDERS for item in _folder(root, engine, harness, harness in declared, surface)]
    return skills + _rules(root, surface.permissions) + _hooks(root, engine, home, surface.hooks)


def exit_code(items: list[Item]) -> int:
    """0 aligned, 1 a deviation, 2 something unmeasured, also beside a deviation; no item at all is no measurement."""
    states = {item.state for item in items}
    return 2 if not items or UNMEASURED in states else int(bool(states & set(DEVIATIONS)))
