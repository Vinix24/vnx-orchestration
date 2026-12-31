#!/usr/bin/env python3
"""CI check: a new command or setting without a line in the docs is refused.

Names come from the code: ``CONFIG_REGISTRY`` (``--names FILE`` replaces it), the installed ``vnx`` with its
subcommands, and the first word of ``bin/vnx``, where another program reads what follows. A command is covered by
``vnx <name>``, a setting by its key, in code marks in a living document. With ``--base``, exit 1 for a new
uncovered name or a grown count. Exit 2 means the check could not run.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_docs_stale_refs import _FENCE_RE, CheckError, _git, in_scanset, prose_lines

KINDS = ("command", "setting")
REGISTRY = "scripts/lib/config_registry.py"
# Own interpreter per tree; main() stops at parse_args, without recorder and re-exec.
_PROBE = r"""
import argparse, contextlib, json, sys
tree, what = sys.argv[1:]
sys.path[:0] = [tree, tree + "/scripts/lib"]
if what == "registry":
    import config_registry
    print(json.dumps(list(config_registry.CONFIG_REGISTRY))); sys.exit()
import vnx_cli.main as cli
assert cli.__file__.startswith(tree), "vnx_cli was not imported from the tree"
with contextlib.suppress(ModuleNotFoundError):
    import vnx_cli._reexec as reexec
    reexec.maybe_reexec_pinned = lambda: None
add = argparse._SubParsersAction.add_parser
def add_parser(self, name, **kwargs):
    parser, frame = add(self, name, **kwargs), sys._getframe(1)
    parser._at = f"{frame.f_code.co_filename[len(tree) + 1:]}:{frame.f_lineno}"
    return parser
argparse._SubParsersAction.add_parser = add_parser
class Built(Exception): pass
def stop(self, *args, **kwargs): raise Built(self)
def listed(parser, path=""):
    for action in parser._actions:
        for n, p in action.choices.items() if isinstance(action, argparse._SubParsersAction) else ():
            yield path + n, p._at
            yield from listed(p, path + n + " ")
argparse.ArgumentParser.parse_args = stop
try:
    getattr(cli.main, "__wrapped__", cli.main)()
except Built as built:
    print(json.dumps(dict(listed(built.args[0]))))
"""


def _probe(tree: Path, what: str):
    command = [sys.executable, "-I", "-B", "-c", _PROBE, str(tree), what]
    done = subprocess.run(command, capture_output=True, text=True, timeout=120)
    if done.returncode != 0 or not done.stdout.strip():
        raise CheckError(f"cannot list the names of {what}: {done.stderr.strip()[-600:]}")
    return json.loads(done.stdout.splitlines()[-1])


def bin_commands(text: str) -> dict[str, str]:
    names, in_main, depth = {}, False, 0
    for no, line in enumerate(text.splitlines(), start=1):
        word = line.strip()
        in_main = in_main or line.startswith("main()")
        if depth == 0:
            depth = int(in_main and word == 'case "$cmd" in')
            continue
        arm = re.match(r"([\w-]+(?:\|[\w-]+)*)\)(?:\s|$)", word) if depth == 1 else None
        if arm: names.update({n: f"bin/vnx:{no}" for n in arm.group(1).split("|") if not n.startswith("-")})
        depth += bool(re.match(r"case\s.*\sin\b", word)) - bool(re.search(r"(^|[\s;])esac\b", word))
        if depth == 0: return names
    raise CheckError('bin/vnx: no complete `case "$cmd" in` inside main()')


def list_names(tree: Path, names_file: str | None) -> dict[str, dict[str, str]]:
    """``{kind: {name: where defined}}``. An absent source lists nothing."""
    commands, settings = {}, {}
    if (tree / "bin/vnx").exists():
        commands = bin_commands((tree / "bin/vnx").read_text(encoding="utf-8"))
    if (tree / "vnx_cli/main.py").exists():
        installed = _probe(tree, "vnx_cli")
        if not installed:
            raise CheckError("vnx_cli/main.py lists no command")
        for name, at in installed.items():
            commands[name] = f"{commands[name]}, {at}" if name in commands else at
    if names_file is not None:
        if (tree / names_file).exists():
            lines = (tree / names_file).read_text(encoding="utf-8").splitlines()
            settings = {ln.strip(): f"{names_file}:{no}" for no, ln in enumerate(lines, 1) if ln.strip()}
    elif (tree / REGISTRY).exists():
        settings = dict.fromkeys(_probe(tree, "registry"), REGISTRY)
    return {"command": commands, "setting": settings}


def code_text(tree: Path) -> str:
    chunks = []
    for rel in _git(tree, "ls-files").splitlines():
        if not in_scanset(rel): continue
        lines = (tree / rel).read_text(encoding="utf-8").splitlines()
        prose = dict(prose_lines(lines))
        chunks.extend(ln for no, ln in enumerate(lines, 1) if no not in prose and not _FENCE_RE.match(ln))
        paragraphs = "\n".join(prose.get(no, "") for no in range(1, len(lines) + 1))
        for paragraph in re.split(r"\n\s*\n", paragraphs):
            spans = re.findall(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)", paragraph, re.DOTALL)
            chunks.extend(body.replace("\n", " ") for _, body in spans)
    return "\n".join(chunks)


def uncovered(names: dict[str, dict[str, str]], code: str) -> dict[str, set[str]]:
    prefix = {"command": r"(?<![\w.-])vnx[ \t]+", "setting": r"(?<![\w-])"}
    return {k: {n for n in names[k] if not re.search(prefix[k] + re.escape(n) + r"(?![\w-])", code)} for k in KINDS}


def _summary(label: str, missing: dict) -> str:
    return f"{label} uncovered: commands {len(missing['command'])}, settings {len(missing['setting'])}"

def _base_state(root: Path, base: str, names_file: str | None):
    commit = _git(root, "rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}").strip()
    with tempfile.TemporaryDirectory() as tmp:
        tree = Path(tmp).resolve()
        # A repository of its own that borrows the objects: nothing is written in ``root``.
        objects = _git(root, "rev-parse", "--path-format=absolute", "--git-path", "objects")
        _git(tree, "init", "-q")
        (tree / ".git/objects/info/alternates").write_text(objects, encoding="utf-8")
        _git(tree, "read-tree", commit)
        _git(tree, "checkout-index", "-a", f"--prefix={tree}{os.sep}")
        names = list_names(tree, names_file)
        return names, uncovered(names, code_text(tree))


def run(root: Path, base: str | None, names_file: str | None) -> int:
    if names_file is not None:
        path = (root / names_file).resolve()
        if not path.is_file() or not path.is_relative_to(root):
            raise CheckError(f"--names must be a file inside the repository: {names_file}")
        names_file = path.relative_to(root).as_posix()
    elif not (root / REGISTRY).exists():
        raise CheckError(f"no registry at {REGISTRY} and no --names file")
    names = list_names(root, names_file)
    if not any(names.values()):
        raise CheckError("zero names found")
    head = uncovered(names, code_text(root))
    if base is None:
        print(_summary("head", head))
        return 0
    old_names, old = _base_state(root, base, names_file)
    refused = 0
    for kind in KINDS:
        new = head[kind] - set(old_names[kind])
        lost = head[kind] - old[kind] - new if len(head[kind]) > len(old[kind]) else set()
        for label, group in (("new", new), ("lost its line:", lost)):
            for name in sorted(group):
                shown = f"vnx {name}" if kind == "command" else name
                print(f"{label} {kind} without a line in the docs: {shown} (defined in {names[kind][name]})")
                refused += 1
    print(_summary("base", old))
    print(_summary("head", head))
    return 1 if refused else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    for flag in ("--base", "--names", "--root"):
        parser.add_argument(flag)
    args = parser.parse_args(argv)
    try:
        root = Path(args.root or _git(Path.cwd(), "rev-parse", "--show-toplevel").strip()).resolve()
        return run(root, args.base, args.names)
    except (CheckError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
