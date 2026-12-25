#!/usr/bin/env python3
"""CI check: every ``VNX_*`` read in Python goes through the register or names its reason.

Track config-een-oppervlak, PR-9a. Over every git-tracked ``.py`` file outside ``tests/``:
1. every quoted ``"VNX_*"`` text is a register key, an allowlist name or a listed marker;
2. wrapper calls from ``env_read_wrappers.txt``; 3. mapping reads ``<receiver>.get("VNX_...")``;
4. a name that is no literal or visible (own or from-imported) module constant fails unless
   its ``file:function`` is in ``env_read_dynamic.txt``;
5. ``config_runtime.get*("VNX_X")`` with a literal name that is not a register key fails.
Shell files (``*.sh`` and extensionless files with a shell shebang, outside ``tests/``) are
scanned by ``env_reads_shell.py``; their Python goes through the layers above. Direct reads of a
register key from a shell file are counted, not failed (PR-9c).
A register key read from ``os.environ`` outside the register modules fails unless allowlisted.
A shell read of an unknown name, or shell text that is not understood, passes when ``env_read_dynamic.txt``
holds ``<file>:<function>:<name>`` (name ``<file>`` for text that is not understood).
List files hold ``<key> <reason>`` lines; an absent marker, wrapper or dynamic list is empty. An allowlist name no tracked non-test file mentions is stale.
"""
from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parent.parent.parent
CI_DIR = Path(__file__).resolve().parent
REGISTER_MODULES = frozenset({"scripts/lib/config_registry.py", "scripts/lib/config_runtime.py"})
sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_reads_shell

_NAME = re.compile(r"VNX_[A-Z][A-Z0-9_]*")
_CONST = re.compile(r"_?[A-Z][A-Z0-9_]*")
_OVERRIDE = "VNX_OVERRIDE_"
_ENVIRON_GET = {"get", "setdefault", "pop"}
_RUNTIME_GETS = {"get", "get_bool", "get_int", "get_float", "get_with_source"}
_REGISTER_READ = "register key read from the environment; read it through config_runtime"
_STALE_SKIP_PREFIXES = ("tests/", "docs/", "claudedocs/", "changelog.d/", "scripts/ci/env_read_")


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    layer: int
    name: str
    message: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: layer {self.layer}: {self.name}: {self.message}"


@dataclass
class Config:
    registry: frozenset
    allowlist: dict = field(default_factory=dict)
    markers: dict = field(default_factory=dict)
    wrappers: dict = field(default_factory=dict)
    dynamic: dict = field(default_factory=dict)


@dataclass
class Report:
    findings: list
    stale: list
    shell_register: int = 0
    unparsed: list = field(default_factory=list)
    allowed: int = 0  # shell findings of layer 6 that a ``file:function:name`` key let through


def _optional_list(path: Path) -> dict:  # only a path that is not there is empty; a dangling link still raises
    return load_list(path) if os.path.lexists(path) else {}


def load_list(path: Path) -> dict:  # ``<key> <reason>`` lines; a missing reason or file is an error
    entries: dict = {}
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, _, reason = line.partition(" ")
        if not reason.strip():
            raise ValueError(f"{path}:{number}: '{key}' has no reason")
        if key in entries:
            raise ValueError(f"{path}:{number}: '{key}' is listed twice")
        entries[key] = reason.strip()
    return entries


def _wrapper_args(entries: dict) -> dict:  # ``callee:index:parameter`` to ``{callee: (index, parameter)}``
    return {c: (int(i), p) for c, i, p in (key.split(":") for key in entries)}


def load_config(ci_dir: Path = CI_DIR) -> Config:
    sys.path.insert(0, str(ROOT / "scripts" / "lib"))
    import config_registry

    return Config(
        registry=frozenset(config_registry.CONFIG_REGISTRY),
        allowlist=load_list(ci_dir / "env_read_allowlist.txt"),
        markers=_optional_list(ci_dir / "env_read_markers.txt"),
        wrappers=_wrapper_args(_optional_list(ci_dir / "env_read_wrappers.txt")),
        dynamic=_optional_list(ci_dir / "env_read_dynamic.txt"),
    )


def _str(node: ast.AST):
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


class _OsNames:
    """Resolve the names a file binds to ``os``, ``os.environ`` and ``os.getenv``, at any depth."""

    def __init__(self, tree: ast.AST):
        self._names = {"module": {"os"}, "environ": set(), "getenv": set()}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                self._names["module"].update(a.asname for a in node.names if a.name == "os" and a.asname)
            elif isinstance(node, ast.ImportFrom) and node.module == "os" and not node.level:
                for a in node.names:
                    for kind in ("environ", "getenv"):
                        if a.name in (kind, "*"):
                            self._names[kind].add(a.asname or kind)

    def is_member(self, node: ast.AST, kind: str) -> bool:
        if isinstance(node, ast.Attribute) and node.attr == kind:
            return isinstance(node.value, ast.Name) and node.value.id in self._names["module"]
        return isinstance(node, ast.Name) and node.id in self._names[kind]


def _classify_call(node: ast.Call, names: _OsNames, wrappers: dict):
    """Return (kind, argument index, parameter name) for a call that reads a name, else None."""
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr in _ENVIRON_GET and names.is_member(func.value, "environ"):
        return "environ", 0, "key"
    if names.is_member(func, "getenv"):
        return "environ", 0, "key"
    name = ast.unparse(func)
    for key in (name, name.rsplit(".", 1)[-1]):
        if key in wrappers:
            return "wrapper", *wrappers[key]
    if isinstance(func, ast.Attribute) and func.attr in _RUNTIME_GETS and ast.unparse(func.value).endswith(("config_runtime", "config_registry")):
        return "runtime", 0, "key"
    if isinstance(func, ast.Attribute) and func.attr == "get":
        return "mapping", 0, "key"
    return None


def _key_arg(call: ast.Call, index: int, param: str):  # a ``**`` splat is returned whole: it never resolves
    if len(call.args) > index:
        return call.args[index]
    named = [k for k in call.keywords if k.arg == param] or [k for k in call.keywords if k.arg is None]
    return (named[0].value if named[0].arg else named[0]) if named else None


def iter_reads(tree: ast.AST, wrappers: dict | None = None):
    """Yield ``(node, kind, name_expr)`` for every read form of V3.7 and the wrapper calls."""
    wrappers = wrappers or {}
    names = _OsNames(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            found = _classify_call(node, names, wrappers)
            if found and (key := _key_arg(node, found[1], found[2])) is not None:
                yield node, found[0], key
        elif isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load) and names.is_member(node.value, "environ"):
            yield node, "environ", node.slice
        elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Subscript) and names.is_member(node.target.value, "environ"):
            yield node.target, "environ", node.target.slice  # ``+=`` reads its Store target
        elif isinstance(node, ast.Compare):
            operands = [node.left, *node.comparators]
            for op, left, right in zip(node.ops, operands, operands[1:]):
                if isinstance(op, (ast.In, ast.NotIn)) and names.is_member(right, "environ"):
                    yield node, "environ", left


def python_reads(tree: ast.AST, name: str) -> int:  # reads of the literal ``name`` in the V3.7 read forms
    return sum(1 for _, kind, expr in iter_reads(tree) if kind == "environ" and _str(expr) == name)


_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


def _binds(node: ast.AST, name: str) -> bool:
    if isinstance(node, ast.Name):
        return node.id == name and not isinstance(node.ctx, ast.Load)
    if isinstance(node, ast.alias):
        return node.name == "*" or (node.asname or node.name.split(".")[0]) == name
    if isinstance(node, (ast.Global, ast.Nonlocal)):
        return name in node.names
    return not isinstance(node, ast.keyword) and name in [getattr(node, a, None) for a in ("name", "arg", "rest")]


def _top_nodes(node: ast.AST):
    for child in ast.iter_child_nodes(node):
        yield child
        if not isinstance(child, _SCOPES):
            yield from _top_nodes(child)


def _module_file(importer: str, node: ast.ImportFrom, trees: dict):
    tail = (node.module or "__init__").replace(".", "/") + ".py"
    if node.level:
        return (PurePosixPath(importer).parents[node.level - 1] / tail).as_posix()
    hits = [r for r in trees if r == tail or r.endswith("/" + tail)]
    near = [r for r in hits if PurePosixPath(r).parent == PurePosixPath(importer).parent]
    return (near or hits)[0] if len(near or hits) == 1 else None


def _module_value(rel, name: str, trees: dict, seen: frozenset = frozenset()):
    """The literal values of ``name`` in ``rel``; None as soon as one of its bindings is not understood."""
    tree = trees.get(rel)
    if tree is None or (rel, name) in seen or any(isinstance(n, ast.Global) and name in n.names for n in ast.walk(tree)):
        return None
    values, unexplained = set(), sum(_binds(n, name) for n in _top_nodes(tree))
    for node in _top_nodes(tree):
        hits = []
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None and _str(node.value) is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            found, hits = {_str(node.value)}, [t for t in targets if isinstance(t, ast.Name) and t.id == name]
        elif isinstance(node, ast.ImportFrom):
            hits = [a for a in node.names if a.name != "*" and _binds(a, name)]
            found = _module_value(_module_file(rel, node, trees), hits[0].name, trees, seen | {(rel, name)}) if hits else None
        if hits:
            if found is None:
                return None
            values |= found
            unexplained -= len(hits)
    return values if values and not unexplained else None


def _resolve(expr: ast.AST, rel: str, trees: dict, parents: dict):  # None: not static at this position
    if _str(expr) is not None:
        return {_str(expr)}
    if not isinstance(expr, ast.Name) or not _CONST.fullmatch(expr.id):
        return None
    scope = expr
    while scope in parents:
        scope = parents[scope]
        if isinstance(scope, _SCOPES) and any(_binds(n, expr.id) for n in ast.walk(scope)):
            return None
    return _module_value(rel, expr.id, trees)


def _owner(node: ast.AST, parents: dict) -> str:
    while node in parents and not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        node = parents[node]
    return getattr(node, "name", "<module>")


def _known(name: str, cfg: Config) -> bool:
    if name in cfg.registry or name in cfg.allowlist or name in cfg.markers:
        return True
    return name.startswith(_OVERRIDE) and "VNX_" + name[len(_OVERRIDE):] in cfg.registry


def _check_literal(name: str, kind: str, node: ast.AST, rel: str, cfg: Config):
    line = node.lineno
    if kind == "runtime":
        if name not in cfg.registry:
            yield Finding(rel, line, 5, name, "config_runtime read of a name that is not a register key")
        return
    if not _known(name, cfg):
        layer = {"wrapper": 2, "mapping": 3}.get(kind, 1)
        yield Finding(rel, line, layer, name, "read of a name that is not in the register or on the allowlist")
    elif kind == "environ" and name in cfg.registry and name not in cfg.allowlist and rel not in REGISTER_MODULES:
        yield Finding(rel, line, 1, name, _REGISTER_READ)


def _check_reads(tree: ast.AST, rel: str, cfg: Config, trees: dict):
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    for node, kind, expr in iter_reads(tree, cfg.wrappers):
        values = _resolve(expr, rel, trees, parents)
        if values is None:
            if kind in ("environ", "wrapper") and rel not in REGISTER_MODULES and f"{rel}:{_owner(node, parents)}" not in cfg.dynamic:
                yield Finding(rel, node.lineno, 4, ast.unparse(expr)[:60], "unresolved name; list file:function in env_read_dynamic.txt")
            continue
        for value in sorted(v for v in values if v.startswith("VNX_")):
            yield from _check_literal(value, kind, node, rel, cfg)


def check_source(source: str, rel: str, cfg: Config, trees: dict | None = None) -> list:
    tree = ast.parse(source, filename=rel)
    found = list(_check_reads(tree, rel, cfg, {**(trees or {}), rel: tree}))
    for node in ast.walk(tree):
        text = _str(node) if isinstance(node, ast.Constant) else None
        if text and _NAME.fullmatch(text) and not _known(text, cfg):
            found.append(Finding(rel, node.lineno, 1, text, "quoted name is not a register key, allowlist name or marker"))
    return sorted(set(found), key=lambda f: (f.path, f.line, f.layer, f.name))


class GitListError(RuntimeError):  # the file list could not be read: there is no verdict on the tree
    pass


def tracked_files(root: Path) -> list:
    try:
        raw = subprocess.check_output(["git", "ls-files", "-z"], cwd=root, stderr=subprocess.PIPE)
    except FileNotFoundError as exc:
        raise GitListError(str(exc)) from exc
    except subprocess.CalledProcessError as exc:
        detail = " ".join((exc.stderr or b"").decode(errors="replace").split()) or "no stderr"
        raise GitListError(f"exit {exc.returncode}: {detail}") from exc
    return [p for p in raw.decode().split("\0") if p]


def _mentioned_names(root: Path, files: list) -> set:
    seen: set = set()
    for rel in files:
        if rel.startswith(_STALE_SKIP_PREFIXES):
            continue
        try:
            seen.update(_NAME.findall((root / rel).read_text(encoding="utf-8")))
        except (UnicodeDecodeError, OSError):
            continue  # vnx-silent-except: a binary or unreadable file mentions no name; the scan goes on
    return seen


def _is_shell(root: Path, rel: str) -> bool:
    if rel.startswith("tests/"):
        return False
    if rel.endswith(".sh"):
        return True
    if PurePosixPath(rel).suffix or (root / rel).is_dir():
        return False
    with (root / rel).open("rb") as handle:  # an unreadable file raises: no verdict
        return bool(env_reads_shell.SHEBANG.match(handle.readline(200)))


def _check_python_block(item, rel: str, cfg: Config, trees: dict, report: Report):
    offset = item.line - 1
    try:
        found = check_source(item.value, rel, cfg, trees)
    except (SyntaxError, ValueError):  # shell fills in values: fall back to the quoted names
        report.unparsed.append(f"{rel}:{item.line}")
        for match in re.finditer(r"""["'](VNX_[A-Z][A-Z0-9_]*)["']""", item.value):
            if not _known(match[1], cfg):
                line = item.line + item.value.count("\n", 0, match.start())
                report.findings.append(Finding(rel, line, 1, match[1], "quoted name in unparsed Python is unknown"))
        return
    for finding in found:
        if finding.message == _REGISTER_READ:
            report.shell_register += 1
        else:
            report.findings.append(replace(finding, line=item.line if item.function == "flat" else finding.line + offset))


def _shell_finding(item, rel: str, name: str, message: str, cfg: Config, report: Report):
    entry = f"{rel}:{item.function}:{name}"
    if entry in cfg.dynamic:
        report.allowed += 1
    else:
        report.findings.append(Finding(rel, item.line, 6, name, f"{message}; list {entry} in env_read_dynamic.txt"))


def check_shell(source: str, rel: str, cfg: Config, trees: dict, report: Report):
    for item in env_reads_shell.scan(source):
        if item.kind == "python":
            _check_python_block(item, rel, cfg, trees, report)
        elif item.kind == "lexfail":
            _shell_finding(item, rel, "<file>", f"shell text not understood: {item.value}", cfg, report)
        elif item.kind == "composed":
            if f"{rel}:{item.function}" not in cfg.dynamic:
                message = f"composed name; list {rel}:{item.function} in env_read_dynamic.txt"
                report.findings.append(Finding(rel, item.line, 4, item.value, message))
        elif not _known(item.value, cfg):
            message = "read of a name that is not in the register or on the allowlist"
            _shell_finding(item, rel, item.value, message, cfg, report)
        elif item.value in cfg.registry:
            report.shell_register += 1


def run(root: Path = ROOT, cfg: Config | None = None, files: list | None = None) -> Report:
    cfg = cfg or load_config()
    files = tracked_files(root) if files is None else files
    sources = {rel: (root / rel).read_text(encoding="utf-8") for rel in files if rel.endswith(".py") and not rel.startswith("tests/")}
    trees = {rel: ast.parse(source, filename=rel) for rel, source in sources.items()}
    findings = [f for rel, source in sources.items() for f in check_source(source, rel, cfg, trees)]
    mentioned = _mentioned_names(root, files)
    report = Report(findings, sorted(n for n in cfg.allowlist if n not in mentioned))
    for rel in (r for r in files if _is_shell(root, r)):
        check_shell((root / rel).read_text(encoding="utf-8"), rel, cfg, trees, report)
    return report


def main() -> int:
    try:
        report = run()
    except GitListError as exc:
        print(f"check_env_reads: git ls-files failed: {exc}", file=sys.stderr)
        return 2
    for item in report.stale:
        print(f"notice: allowlist name {item} is read by no file any more; remove it")
    for where in report.unparsed:
        print(f"notice: {where}: Python block does not parse; only its quoted names were checked")
    print(f"check_env_reads: {report.shell_register} direct register key read(s) in shell files (not failed)")
    if report.allowed:
        print(f"notice: {report.allowed} shell finding(s) allowed by env_read_dynamic.txt")
    for finding in report.findings:
        print(finding)
    print(f"check_env_reads: {len(report.findings)} finding(s), {len(report.stale)} stale allowlist name(s)")
    return 1 if report.findings else 0


if __name__ == "__main__":
    sys.exit(main())
