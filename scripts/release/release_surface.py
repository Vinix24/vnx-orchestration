#!/usr/bin/env python3
"""Keep templates/release_surface.json, the names, permission rules and hooks a release ships and dropped (ADR-125, decision 3).

``write`` makes it from the tracked files under skills/ and the rules and hooks in the settings template; run it in the PR that
adds, drops or renames one. What was on
``shipped`` and is gone moves to ``retired``, and leaves it only when it ships again. ``seed-retired`` does the same with
the history of all release tags (done once). ``check`` exits 1 and names each difference when the list is
stale, or when a name, rule or hook of the merge base is on neither list. Exit 2: the list or git could not be read.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Iterable, Optional

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "lib"))

from atomic_io import atomic_write_text
from project_alignment import (COPIED, COPIES, RULE_LISTS, SCHEMA, SURFACE_PATH, TEMPLATE, Hook, Hooks, Permissions,
                               Rules, Surface, Unreadable, parse_rules, parse_surface, template_hooks)
from vnx_skills import SKILL_OPT_OUT_MARKER


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8")
    if done.returncode:
        raise Unreadable(f"git {args[0]} failed (exit {done.returncode})")
    return done.stdout


def _shipped(listing: str) -> frozenset[str]:
    """Each skill, and each file as ``skill/path``, in a ``-z`` listing of ``skills/``; no skill that opted out."""
    files = [tuple(path.split("/", 2)[1:]) for path in listing.split("\0") if path.count("/") > 1]
    opted_out = {skill for skill, path in files if path == SKILL_OPT_OUT_MARKER}
    return frozenset(label for skill, path in files if skill not in opted_out for label in (skill, f"{skill}/{path}"))


def _template_rules(text: str) -> Rules:
    data = json.loads(text)
    rules = parse_rules(data.get("permissions") if isinstance(data, dict) else None)
    if not any(rules.values()):
        raise Unreadable(f"no permission rule in {TEMPLATE}")
    return rules


def _template_hooks(text: str) -> frozenset[Hook]:
    """The hooks of a settings template, and each script among them that is copied into the project."""
    hooks = template_hooks(json.loads(text))
    copied = {path for hook in hooks for path in hook.scripts if path.startswith(COPIES + "/")}
    return frozenset([*hooks, *(Hook(COPIED, "", (path,)) for path in copied)])


def _all_hooks(hooks: Optional[Hooks]) -> frozenset[Hook]:
    return hooks.shipped | hooks.retired if hooks else frozenset()


def _all_rules(*groups: Rules) -> Rules:
    return {name: tuple(sorted({rule for group in groups for rule in group[name]})) for name in RULE_LISTS}


def _dropped(before: Optional[Permissions], now: Rules, history: Rules) -> Permissions:
    old = _all_rules(history, *((before.shipped, before.retired) if before else ()))
    return Permissions(now, {name: tuple(rule for rule in old[name] if rule not in now[name]) for name in RULE_LISTS})


def build(repo: Path, before: Surface, history: Optional[Rules] = None, old: frozenset[Hook] = frozenset()) -> Surface:
    """The lists for the tracked files; what ``before`` names and the tree does not ship is retired."""
    now = _shipped(_git(repo, "ls-files", "-z", "--", "skills"))
    if not now:
        raise Unreadable("no tracked skill under skills/")
    template = (repo / TEMPLATE).read_text(encoding="utf-8")
    rules, hooks = _template_rules(template), _template_hooks(template)
    permissions = _dropped(before.permissions, rules, history or _all_rules())
    return Surface(now, (before.shipped | before.retired) - now, permissions,
                   Hooks(hooks, (_all_hooks(before.hooks) | old) - hooks))


def _render(node: object, pad: str = "") -> str:
    """JSON with one line per skill, so that a change of one skill is a change of one line."""
    if not isinstance(node, dict) or not node:
        return json.dumps(node)
    lines = (f"{pad} {json.dumps(key)}: {_render(value, pad + ' ')}" for key, value in node.items())
    return "{\n" + ",\n".join(lines) + f"\n{pad}}}"


def _files(labels: Iterable[str]) -> dict[str, list[str]]:
    pairs = sorted(label.split("/", 1) for label in labels if "/" in label)
    return {skill: [path for name, path in pairs if name == skill] for skill, _ in pairs}


def _hook_rows(hooks: frozenset[Hook]) -> dict:
    events: dict[str, list[dict]] = {}
    for hook in sorted(hook for hook in hooks if hook.event != COPIED):
        events.setdefault(hook.event, []).append({"matcher": hook.matcher, "scripts": list(hook.scripts)})
    return {"events": events, "copied": sorted(hook.scripts[0] for hook in hooks if hook.event == COPIED)}


def write(repo: Path, history: frozenset[str] = frozenset(), rules: Optional[Rules] = None,
          hooks: frozenset[Hook] = frozenset()) -> None:
    """Write the list; ``history``, ``rules`` and ``hooks`` are what earlier releases shipped. A key it does not make stays."""
    path = repo / SURFACE_PATH
    text = path.read_text(encoding="utf-8") if path.exists() else None
    before = parse_surface(text) if text is not None else Surface(frozenset(), frozenset())
    now = build(repo, Surface(before.shipped | history, before.retired, before.permissions, before.hooks), rules, hooks)
    skills = {"shipped": _files(now.shipped), "retired": {
        "skills": sorted(name for name in now.retired if "/" not in name), "files": _files(now.retired)}}
    permissions = {"shipped": now.permissions.shipped, "retired": now.permissions.retired}
    made = {"schema": SCHEMA, "skills": skills, "permissions": permissions,
            "hooks": {"shipped": _hook_rows(now.hooks.shipped), "retired": _hook_rows(now.hooks.retired)}}
    atomic_write_text(path, _render({**json.loads(text or "{}"), **made}) + "\n")


def _tags(repo: Path) -> list[str]:
    tags = _git(repo, "tag", "--list").split()
    if not tags:
        raise Unreadable("no release tag; fetch the tags first")
    return tags


def released(repo: Path) -> frozenset[str]:
    """What any release tag ships."""
    tags = _tags(repo)
    return frozenset().union(*(_shipped(_git(repo, "ls-tree", "-rz", "--name-only", tag, "--", "skills")) for tag in tags))


def released_settings(repo: Path) -> tuple[Rules, frozenset[Hook]]:
    """The rules and hooks of the template of any release tag; a tag from before the template has none."""
    texts = [_git(repo, "show", f"{tag}:{TEMPLATE}") for tag in _tags(repo)
             if _git(repo, "ls-tree", "--name-only", tag, "--", TEMPLATE)]
    return _all_rules(*map(_template_rules, texts)), frozenset().union(*map(_template_hooks, texts))


def _stale_rules(have: Optional[Permissions], want: Permissions) -> list[str]:
    if have is None:
        return ["permissions: stale, not on the list"]
    problems = []
    for name in RULE_LISTS:
        for side, listed, wanted in (("shipped", have.shipped, want.shipped), ("retired", have.retired, want.retired)):
            new = sorted(set(wanted[name]) - set(listed[name]))
            problems += [f"permissions.{name} {rule}: stale, not on {side}" for rule in new]
        if set(have.shipped[name]) == set(want.shipped[name]) and have.shipped[name] != want.shipped[name]:
            problems.append(f"permissions.{name}: stale, not in the order of the template")
    return problems


def _vanished_rules(before: Optional[Permissions], have: Optional[Permissions]) -> list[str]:
    if before is None:
        return []
    old = _all_rules(before.shipped, before.retired)
    kept = _all_rules(have.shipped, have.retired) if have else _all_rules()
    return [f"permissions.{name} {rule}: vanished from both lists; put it on retired"
            for name in RULE_LISTS for rule in old[name] if rule not in kept[name]]


def _hook_problems(hooks: frozenset[Hook], problem: str) -> list[str]:
    return [f"hooks.{hook.event} {hook.matcher!r} {', '.join(hook.scripts)}: {problem}" for hook in sorted(hooks)]


def _stale_hooks(have: Optional[Hooks], want: Hooks) -> list[str]:
    if have is None:
        return ["hooks: stale, not on the list"]
    return (_hook_problems(want.shipped - have.shipped, "stale, not on shipped")
            + _hook_problems(want.retired - have.retired, "stale, not on retired"))


def check(repo: Path, base: str = "origin/main") -> tuple[list[str], str]:
    """What is wrong with the list, and what the comparison with the merge base came to."""
    if not (repo / SURFACE_PATH).exists():
        return [f"{SURFACE_PATH} is not there"], "not checked: there is no list"
    have = parse_surface((repo / SURFACE_PATH).read_text(encoding="utf-8"))
    want = build(repo, have)
    problems = [f"{name}: stale, not on shipped" for name in sorted(want.shipped - have.shipped)]
    problems += [f"{name}: stale, not on retired" for name in sorted(want.retired - have.retired)]
    problems += _stale_rules(have.permissions, want.permissions) + _stale_hooks(have.hooks, want.hooks)
    try:
        commit = _git(repo, "merge-base", base, "HEAD").strip()
    except Unreadable:
        return problems, f"not checked: none with {base}, so a name that vanished from both lists is not seen"
    if not _git(repo, "ls-tree", "--name-only", commit, "--", SURFACE_PATH):
        return problems, "it has no list yet, so no name can have vanished"
    before = parse_surface(_git(repo, "show", f"{commit}:{SURFACE_PATH}"))
    vanished = (before.shipped | before.retired) - (have.shipped | have.retired)
    problems += [f"{name}: vanished from both lists; put it on retired" for name in sorted(vanished)]
    problems += _hook_problems(_all_hooks(before.hooks) - _all_hooks(have.hooks), "vanished from both lists; put it on retired")
    return problems + _vanished_rules(before.permissions, have.permissions), "compared"


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n", 1)[0])
    parser.add_argument("verb", choices=["write", "check", "seed-retired"])
    parser.add_argument("--repo", type=Path, default=ROOT)
    args = parser.parse_args(argv)
    try:
        if args.verb != "check":
            seed = args.verb == "seed-retired"
            write(args.repo, *((released(args.repo), *released_settings(args.repo)) if seed else ()))
            return 0
        problems, note = check(args.repo)
    except (Unreadable, OSError, ValueError) as exc:
        print(f"release_surface: {exc}", file=sys.stderr)
        return 2
    print("\n".join([*problems, f"merge base: {note}"]))
    return int(bool(problems))


if __name__ == "__main__":
    raise SystemExit(main())
