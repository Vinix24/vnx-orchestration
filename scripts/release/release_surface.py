#!/usr/bin/env python3
"""Keep templates/release_surface.json, the names a release ships and the names it dropped (ADR-125, decision 3).

``write`` makes it from the tracked files under skills/; run it in the PR that adds, drops or renames one. What was on
``shipped`` and is gone moves to ``retired``, and leaves it only when it ships again. ``seed-retired`` does the same with
the history of all release tags (done once, in FC-1b). ``check`` exits 1 and names each difference when the list is
stale, or when a name of the merge base is on neither list. Exit 2: the list or git could not be read.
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
from project_alignment import SCHEMA, SURFACE_PATH, Surface, Unreadable, parse_surface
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


def build(repo: Path, before: Surface) -> Surface:
    """The lists for the tracked files; what ``before`` names and the tree does not ship is retired."""
    now = _shipped(_git(repo, "ls-files", "-z", "--", "skills"))
    if not now:
        raise Unreadable("no tracked skill under skills/")
    return Surface(now, (before.shipped | before.retired) - now)


def _render(node: object, pad: str = "") -> str:
    """JSON with one line per skill, so that a change of one skill is a change of one line."""
    if not isinstance(node, dict) or not node:
        return json.dumps(node)
    lines = (f"{pad} {json.dumps(key)}: {_render(value, pad + ' ')}" for key, value in node.items())
    return "{\n" + ",\n".join(lines) + f"\n{pad}}}"


def _files(labels: Iterable[str]) -> dict[str, list[str]]:
    pairs = sorted(label.split("/", 1) for label in labels if "/" in label)
    return {skill: [path for name, path in pairs if name == skill] for skill, _ in pairs}


def write(repo: Path, history: frozenset[str] = frozenset()) -> None:
    """Write the list; ``history`` is what earlier releases shipped. A key that is not about skills stays."""
    path = repo / SURFACE_PATH
    text = path.read_text(encoding="utf-8") if path.exists() else None
    before = parse_surface(text) if text is not None else Surface(frozenset(), frozenset())
    now = build(repo, Surface(before.shipped | history, before.retired))
    skills = {"shipped": _files(now.shipped), "retired": {
        "skills": sorted(name for name in now.retired if "/" not in name), "files": _files(now.retired)}}
    atomic_write_text(path, _render({**json.loads(text or "{}"), "schema": SCHEMA, "skills": skills}) + "\n")


def released(repo: Path) -> frozenset[str]:
    """What any release tag ships."""
    tags = _git(repo, "tag", "--list").split()
    if not tags:
        raise Unreadable("no release tag; fetch the tags first")
    return frozenset().union(*(_shipped(_git(repo, "ls-tree", "-rz", "--name-only", tag, "--", "skills")) for tag in tags))


def check(repo: Path, base: str = "origin/main") -> tuple[list[str], str]:
    """What is wrong with the list, and what the comparison with the merge base came to."""
    if not (repo / SURFACE_PATH).exists():
        return [f"{SURFACE_PATH} is not there"], "not checked: there is no list"
    have = parse_surface((repo / SURFACE_PATH).read_text(encoding="utf-8"))
    want = build(repo, have)
    problems = [f"{name}: stale, not on shipped" for name in sorted(want.shipped - have.shipped)]
    problems += [f"{name}: stale, not on retired" for name in sorted(want.retired - have.retired)]
    try:
        commit = _git(repo, "merge-base", base, "HEAD").strip()
    except Unreadable:
        return problems, f"not checked: none with {base}, so a name that vanished from both lists is not seen"
    if not _git(repo, "ls-tree", "--name-only", commit, "--", SURFACE_PATH):
        return problems, "it has no list yet, so no name can have vanished"
    before = parse_surface(_git(repo, "show", f"{commit}:{SURFACE_PATH}"))
    vanished = (before.shipped | before.retired) - (have.shipped | have.retired)
    return problems + [f"{name}: vanished from both lists; put it on retired" for name in sorted(vanished)], "compared"


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n", 1)[0])
    parser.add_argument("verb", choices=["write", "check", "seed-retired"])
    parser.add_argument("--repo", type=Path, default=ROOT)
    args = parser.parse_args(argv)
    try:
        if args.verb != "check":
            write(args.repo, released(args.repo) if args.verb == "seed-retired" else frozenset())
            return 0
        problems, note = check(args.repo)
    except (Unreadable, OSError, ValueError) as exc:
        print(f"release_surface: {exc}", file=sys.stderr)
        return 2
    print("\n".join([*problems, f"merge base: {note}"]))
    return int(bool(problems))


if __name__ == "__main__":
    raise SystemExit(main())
