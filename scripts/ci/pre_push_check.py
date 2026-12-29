#!/usr/bin/env python3
"""Pre-push check: run what CI would run on the files this branch touched.

Usage: pre_push_check.py [--base origin/main] [--repo <dir>] [--record <path>] [--command <shell command>]

Touched files are `git diff --name-only --diff-filter=d <base>...HEAD`
(committed work only, deleted files left out). Steps, in order, each with a
one-line result:

  compile        python3.11 -m py_compile on every touched .py (CI compiles on 3.11)
  lint patterns  the added lines of touched scripts/ .py files, piped
                 to scripts/ci_lint_patterns.py --scan-stdin (the CI Lint Patterns job)
  ratchet        scripts/ci/check_function_size_ratchet.py --base <base> --head HEAD
  tests          pytest on the selected test files (xdist -n 4 when importable).
                 Selection reasons: a touched test file; b neighbour by name
                 (tests/test_<stem>.py, tests/test_<stem>_*.py); c a test that imports
                 the module (the dotted origin must fit; a bare string only outside a
                 package; an origin that cannot be read stays selected); d a test that names the file as a string, builds its
                 directory from path segments, or globs/walks a directory holding it.
                 Failures are rerun on the merge base: the step is green only when every
                 failing node id also fails there (recorded as `pre_existing`).

A step whose script is not in the repo is skipped. Default steps run only in the VNX repo.
--record <path>: removes any old record, then writes head_sha, tree, verdict and (when red) the
masked, capped output tail. A run that dies leaves none. The lane reads it as data.

A red record also holds ``cause`` (ADR-100 A6): ``sandbox_refused`` (every red step, and every new
test failure, shows a line of REFUSAL_LINES), ``test_failure`` (a test failed, nothing mentions a
refusal) or ``unknown`` (all else). The T0 and the report reader read it; no gate branches on it.

Plug-in (R1, #3156; ADR-105): `pre_push_command: "<shell command>"` in `.vnx/config.yml`
(flat `key: value`). When set, that command runs from the repo root instead of
the default steps and its exit code decides; its stdout and stderr are captured,
so a red record holds them (docs/operations/CONSUMER_PRE_PUSH.md). With neither the default scripts
nor a command the check prints `no command configured` and exits 0.

Each step's subprocess has a timeout (VNX_PRE_PUSH_STEP_TIMEOUT seconds, default 1800);
a step that runs past it is red with reason `timeout`.

Exit codes: 0 green, 1 red, 2 bad input (not a git repo, unknown base, unreadable config).
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import importlib.util
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import atomic_io  # noqa: E402
import secret_patterns  # noqa: E402

RECORD_MAX_LINES = 60
RECORD_MAX_BYTES = 8 * 1024
FABRIC_MARKER = "scripts/ci/pre_push_check.py"
CONFIG_FILE = ".vnx/config.yml"  # holds pre_push_command
RECORD_IGNORED = (".vnx/report", ".vnx/pr")

RED_TAIL = "pre-push check: RED, do not push. Fix, commit, run it again."
NO_COMMAND = "pre-push check: no command configured (.vnx/config.yml pre_push_command)"
NO_PY311 = "python3.11 not found: CI compiles on 3.11"
LINT_SCRIPT = "scripts/ci_lint_patterns.py"
RATCHET_SCRIPT = "scripts/ci/check_function_size_ratchet.py"
CODE_DIRS = ("scripts/", "bin/", "hooks/", "vnx_cli/")
GENERIC_NAMES = {"__init__.py", "conftest.py"}
STEP_TIMEOUT_ENV = "VNX_PRE_PUSH_STEP_TIMEOUT"
DEFAULT_STEP_TIMEOUT = 1800.0  # serial selections took up to 1170 s on a Mac without xdist
NODEID_PLUGIN = "pre_push_nodeids"  # scripts/ci/pre_push_nodeids.py
# The closed list of refusal lines. Each is anchored to the line macOS or Python prints, so a quoted
# string in test source does not count; ``lane_unsandboxed`` alone is normal test output, so only
# claude_sandbox's refusal that carries the EPERM itself is listed.
REFUSAL_LINES = tuple(re.compile(p, re.MULTILINE) for p in (
    r"^(?:E\s+|(?:FAILED|ERROR) \S+ - )?(?:PermissionError|(?:[\w.]*LaneUnsandboxed): lane_unsandboxed)"
    r":.*\[Errno 1\] Operation not permitted",
    # shell tools and sandbox-exec: "<program>: ...: Operation not permitted"
    r"^(?:E\s+)?(?!\w*(?:Error|Exception)\b|assert\b|Failed\b)[\w./-]+: (?:.*: )?Operation not permitted$",
    r"^[^'\"=\n]*Sandbox: [^()\n]+\(\d+\) deny\(\d+\) [a-z]",  # the Seatbelt violation log line
))
REFUSAL_MENTION = re.compile(r"Operation not permitted|\bdeny\(\d+\)")
PYTEST_SUMMARY = re.compile(r"^(?:FAILED|ERROR) \S+\.py(?:::| - |$).*$", re.MULTILINE)


class BadInput(Exception):
    """The check could not run: bad repo, base or config (exit 2)."""


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if proc.returncode != 0:
        raise BadInput(f"git {' '.join(args)} failed: {proc.stderr.strip() or proc.stdout.strip()}")
    return proc.stdout


def touched_files(repo: Path, base: str) -> list[str]:
    out = git(repo, "diff", "--name-only", "--diff-filter=d", f"{base}...HEAD")
    return [line for line in out.splitlines() if line]


def read_config_command(repo: Path) -> str | None:
    cfg = repo / CONFIG_FILE
    if not cfg.is_file():
        return None
    try:
        text = cfg.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise BadInput(f"cannot read {cfg}: {exc}") from exc
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if sep and key.strip() == "pre_push_command":
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            return value or None
    return None


# --- test selection ---------------------------------------------------------------------------


def _const_runs(items: list) -> list[str]:
    runs, cur = [], []
    for item in items + [None]:
        if isinstance(item, str):
            cur.extend(p for p in item.split("/") if p)
        else:
            if cur:
                runs.append("/".join(cur))
            cur = []
    return runs


def _flatten_div(node: ast.AST) -> list:
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return _flatten_div(node.left) + _flatten_div(node.right)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    return [None]


def _is_sys_path_call(node: ast.AST) -> bool:
    func = getattr(node, "func", None)
    return (isinstance(node, ast.Call) and isinstance(func, ast.Attribute) and func.attr in {"insert", "append"}
            and isinstance(func.value, ast.Attribute) and func.value.attr == "path")


def _receiver_chains(node: ast.AST, names: dict[str, list[str]]) -> list[str]:
    """Path chains a glob/walk/copytree receiver resolves to (a name, a chain, str(x), Path(x))."""
    if isinstance(node, ast.Name):
        return names.get(node.id, [])
    if isinstance(node, ast.BinOp):
        return _const_runs(_flatten_div(node))
    if isinstance(node, ast.Call):
        return [c for a in node.args for c in _receiver_chains(a, names)]
    return []


def _globbed_chains(tree: ast.AST) -> list[str]:
    names: dict[str, list[str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.BinOp):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names[target.id] = _const_runs(_flatten_div(node.value))
    out: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        attr = node.func.attr
        if attr in {"rglob", "glob", "iterdir"}:
            out.extend(_receiver_chains(node.func.value, names))
        elif attr in {"walk", "copytree"} and node.args:
            out.extend(_receiver_chains(node.args[0], names))
    return out


def _import_origins(node: ast.Import | ast.ImportFrom) -> list[tuple[str, str]]:
    """``(module, name)`` per imported alias; ``import a.b`` has no name, ``from . import x`` no module."""
    if isinstance(node, ast.Import):
        return [(a.name, "") for a in node.names]
    return [(node.module or "", a.name) for a in node.names]


def _is_unreadable_import(node: ast.AST) -> bool:
    """A dynamic import whose module the source does not spell out in full."""
    if not isinstance(node, ast.Call):
        return False
    called = getattr(node.func, "attr", getattr(node.func, "id", ""))
    if called not in {"import_module", "__import__", "importorskip"}:
        return False
    first = node.args[0] if node.args else None
    if not (isinstance(first, ast.Constant) and isinstance(first.value, str)) or first.value.startswith("."):
        return True
    return called == "__import__" and (len(node.args) > 3 or any(k.arg == "fromlist" for k in node.keywords))


def test_facts(text: str) -> dict:
    """Static facts about one test file: literals, imports, path chains, glob use."""
    facts = {"literals": [], "imports": set(), "chains": [], "path_chains": [], "globbed": [],
             "unparsed": False, "unreadable_import": False}
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        facts["literals"] = [text]  # unparseable: fall back to plain text, never skip it
        facts["unparsed"] = True
        return facts
    facts["globbed"] = _globbed_chains(tree)
    inner = {id(n.left) for n in ast.walk(tree) if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Div)}
    # A chain only put on sys.path is an import root, not a read: kept apart, used with a glob.
    on_path = {id(sub) for n in ast.walk(tree) if _is_sys_path_call(n) for a in n.args for sub in ast.walk(a)}
    facts["unreadable_import"] = any(_is_unreadable_import(n) for n in ast.walk(tree))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            facts["literals"].append(node.value)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            facts["imports"].update(_import_origins(node))
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div) and id(node) not in inner:
            runs = _const_runs(_flatten_div(node))
            facts["path_chains" if id(node) in on_path else "chains"].extend(runs)
        elif isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "join":
            args = [a.value if isinstance(a, ast.Constant) and isinstance(a.value, str) else None for a in node.args]
            facts["chains"].extend(_const_runs(args))
    return facts


def _name_in(literal: str, name: str) -> bool:
    return re.search(rf"(?<![\w.-]){re.escape(name)}(?![\w])", literal) is not None


def _reason_d(facts: dict, path: str) -> str | None:
    base = path.rsplit("/", 1)[-1]
    named = "." in base and base not in GENERIC_NAMES  # a bare name like `vnx` is too common a word
    for lit in facts["literals"]:
        if path in lit or (named and _name_in(lit, base)):
            return f"d: names {base}"
    # `git ls-files` scans the whole repo: every chain the test builds counts as scanned.
    scans_repo = "ls-files" in "".join(facts["literals"])
    chains = facts["chains"] + (facts["path_chains"] if scans_repo else [])
    for chain in chains:
        if path == chain or path.startswith(chain + "/"):
            # A code dir is on sys.path or imported all the time: it only counts when the
            # test globs, walks or copies that very dir. A data dir (schemas/migrations) counts alone.
            if scans_repo or chain in facts["globbed"] or ("/" in chain and not (chain + "/").startswith(CODE_DIRS)):
                return f"d: reads {chain}/"
    return None


def _imports_module(path: str, facts: dict, in_package: bool) -> bool:
    """Reason c: the test imports the module at ``path``, or nothing shows that it does not."""
    stem, parent = Path(path).stem, Path(path).parent.name
    if facts["unparsed"]:
        return any(re.search(rf"\b{re.escape(stem)}\b", lit) for lit in facts["literals"])
    for module, name in facts["imports"]:
        last = module.split(".")[-1]
        # no module part (``from . import x``): only the name is there to match on
        if last == stem or (name == stem and (not module or last == parent)):
            return True
    dotted = re.compile(rf"(?<![\w-]){re.escape(parent)}\.{re.escape(stem)}$")
    if parent and any(dotted.search(lit) for lit in facts["literals"]):
        return True
    bare_counts = not in_package or facts["unreadable_import"]
    return bare_counts and stem in facts["literals"]


def reasons_for(path: str, test: str, facts: dict, in_package: bool) -> list[str]:
    out = []
    stem = Path(path).stem
    if path == test:
        out.append("a: touched test")
    name = Path(test).name
    if path.endswith(".py") and not path.startswith("tests/"):
        if name == f"test_{stem}.py" or (name.startswith(f"test_{stem}_") and name.endswith(".py")):
            out.append("b: neighbour by name")
        if _imports_module(path, facts, in_package):
            out.append("c: imports module")
    d = _reason_d(facts, path)
    if d:
        out.append(d)
    return out


def select_tests(repo: Path, touched: list[str]) -> dict[str, list[str]]:
    selected: dict[str, list[str]] = {}
    in_package = {path: (repo / path).parent.joinpath("__init__.py").is_file() for path in touched}
    tests = sorted(p.relative_to(repo).as_posix() for p in (repo / "tests").rglob("test_*.py"))
    for test in tests:
        try:
            facts = test_facts((repo / test).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            selected[test] = ["d: unreadable, selected to stay blocking"]
            continue
        for path in touched:
            for reason in reasons_for(path, test, facts, in_package[path]):
                selected.setdefault(test, []).append(f"{reason} [{path}]")
    return selected


# --- steps ------------------------------------------------------------------------------------


class StepTimeout(Exception):
    """A step's subprocess ran past the step timeout (the step is red, reason ``timeout``)."""


def step_timeout() -> float:
    """Seconds each step may run: ``VNX_PRE_PUSH_STEP_TIMEOUT`` or the default; bad value is BadInput."""
    raw = os.environ.get(STEP_TIMEOUT_ENV)
    if raw is None or not raw.strip():
        return DEFAULT_STEP_TIMEOUT
    try:
        value = float(raw)
    except ValueError:
        raise BadInput(f"{STEP_TIMEOUT_ENV} is not a number: {raw!r}") from None
    if not value > 0 or value == float("inf"):
        raise BadInput(f"{STEP_TIMEOUT_ENV} must be a positive finite number: {raw!r}")
    return value


def ci_env() -> dict[str, str]:
    """The environment CI gives pytest: no operator git identity or global git config."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_")) and k != "EMAIL"}
    env.update({"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "user.useConfigOnly", "GIT_CONFIG_VALUE_0": "true"})
    return env


def command_env() -> dict[str, str]:
    """The plug-in command's environment: Python and pytest leave no caches that ``--record`` reads as dirty."""
    addopts = f"{os.environ.get('PYTEST_ADDOPTS', '')} -p no:cacheprovider".strip()
    return {**os.environ, "PYTEST_ADDOPTS": addopts, "PYTHONDONTWRITEBYTECODE": "1"}


def _run(cmd: list[str], repo: Path, stdin: str | None = None, env: dict | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            cmd, cwd=repo, input=stdin, capture_output=True, text=True, timeout=step_timeout(), env=env
        )
    except subprocess.TimeoutExpired as exc:
        raise StepTimeout(" ".join(cmd[:3])) from exc


def guarded(name: str, step, red: list | None = None, failures: list[str] | None = None) -> bool:
    """Run one step; a timeout is a red step with reason ``timeout``, never a hang.

    A red step adds ``(text, is_junit_failure)`` to ``red``: one per entry the step put in
    ``failures``, else one with the step's whole output."""
    tee = _Tee(sys.stdout)
    with contextlib.redirect_stdout(tee):
        try:
            ok = step()
        except StepTimeout:
            print(f"[RED] {name}: timeout (reason: timeout, limit {step_timeout():g}s via {STEP_TIMEOUT_ENV})")
            ok = False
    if not ok and red is not None:
        red.extend([(text, True) for text in failures or []] or [(tee.getvalue(), False)])
    return ok


def _unit_cause(text: str, junit: bool) -> str:
    """One red step or new test failure: sandbox_refused, test_failure, mentioned or unknown."""
    if "(reason: timeout" in text:
        return "unknown"
    summary = PYTEST_SUMMARY.findall(text)
    refused = any(p.search(text) for p in REFUSAL_LINES)
    if refused and all(any(p.search(line) for p in REFUSAL_LINES) for line in summary):
        return "sandbox_refused"
    if refused or REFUSAL_MENTION.search(text):
        return "mentioned"  # a refusal next to something else, or in a form not on the list
    return "test_failure" if junit or summary else "unknown"


def red_cause(red: list[tuple[str, bool]]) -> str:
    """The ``cause`` of a red record; anything mixed or unrecognised is ``unknown``."""
    causes = {_unit_cause(text, junit) for text, junit in red}
    if causes == {"sandbox_refused"}:
        return "sandbox_refused"
    if "test_failure" in causes and not causes & {"sandbox_refused", "mentioned"}:
        return "test_failure"
    return "unknown"


def step_compile(repo: Path, touched: list[str]) -> bool:
    files = [f for f in touched if f.endswith(".py") and (repo / f).is_file()]
    if not files:
        print("[ok] compile: no .py files touched")
        return True
    py311 = shutil.which("python3.11")
    if not py311:
        print(f"[RED] compile: {NO_PY311}")
        return False
    proc = _run([py311, "-m", "py_compile", *files], repo)
    if proc.returncode != 0:
        print("[RED] compile: py_compile failed on python3.11")
        print((proc.stderr + proc.stdout).rstrip())
        return False
    print(f"[ok] compile: {len(files)} file(s) on python3.11")
    return True


def step_lint(repo: Path, base: str, touched: list[str]) -> bool:
    if not (repo / LINT_SCRIPT).is_file():
        print(f"skipped: lint patterns ({LINT_SCRIPT} not in this repo)")
        return True
    files = [f for f in touched if re.match(r"^scripts/.*\.py$", f)]
    if not files:
        print("[ok] lint patterns: no scripts/ .py touched")
        return True
    diff = _run(["git", "diff", "--unified=0", f"{base}...HEAD", "--", *files], repo)
    if diff.returncode != 0:
        raise BadInput(f"git diff failed: {diff.stderr.strip()}")
    added = [ln[1:] for ln in diff.stdout.splitlines() if re.match(r"^\+[^+]", ln)]
    if not added:
        print("[ok] lint patterns: no added lines in target files")
        return True
    proc = _run([sys.executable, LINT_SCRIPT, "--scan-stdin"], repo, "\n".join(added) + "\n")
    if proc.returncode != 0:
        print("[RED] lint patterns")
        print((proc.stdout + proc.stderr).rstrip())
        return False
    print(f"[ok] lint patterns: {len(added)} added line(s) scanned")
    return True


def step_ratchet(repo: Path, base: str) -> bool:
    if not (repo / RATCHET_SCRIPT).is_file():
        print(f"skipped: ratchet ({RATCHET_SCRIPT} not in this repo)")
        return True
    proc = _run([sys.executable, RATCHET_SCRIPT, "--base", base, "--head", "HEAD"], repo)
    if proc.returncode != 0:
        print("[RED] ratchet")
        print((proc.stdout + proc.stderr).rstrip())
        return False
    print("[ok] ratchet: " + (proc.stdout.strip().splitlines() or ["clean"])[-1])
    return True


class Unproven(Exception):
    """The base comparison proves nothing, so the tests step stays red."""


def _pytest(cwd: Path, targets: list[str], work: Path, env: dict) -> tuple[subprocess.CompletedProcess, Path]:
    xml = work / f"{cwd.name}.junit.xml"
    cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *targets]  # no cache: --record
    cmd += ["-p", NODEID_PLUGIN, "--maxfail=0", f"--junitxml={xml}"]  # maxfail: no test may stay unrun
    if importlib.util.find_spec("xdist") is not None:
        cmd += ["-p", "xdist", "-n", "4"]
    path = os.pathsep.join(p for p in (env.get("PYTHONPATH"), str(work)) if p)
    return _run(cmd, cwd, env={**env, "PYTHONPATH": path}), xml


def junit_results(xml: Path) -> dict[str, str | None]:
    """Node id -> failure text, or None when that test did not fail."""
    try:
        root = ET.parse(xml).getroot()
    except (OSError, ET.ParseError) as exc:
        raise Unproven(f"no readable junit XML: {exc}") from exc
    results: dict[str, str | None] = {}
    for case in root.iter("testcase"):
        bad = [child for child in case if child.tag in ("failure", "error")]
        nodeid = next((p.get("value") for p in case.iter("property") if p.get("name") == "vnx_nodeid"), None)
        if any("crashed while running" in (child.get("message") or "") for child in bad):
            raise Unproven(f"a test worker crashed: {case.get('name')}")
        if bad and not nodeid:
            raise Unproven(f"failure without a node id (collection or internal error): {case.get('name')}")
        if bad:
            results[nodeid] = bad[0].text or bad[0].get("message") or ""
        elif nodeid:
            results.setdefault(nodeid, None)
    return results


def _base_env(repo: Path, clone: Path) -> dict[str, str]:
    """``ci_env()`` with every path into the head worktree moved to the base copy (never import head code)."""

    def move(entry: str) -> str:
        inside = entry == str(repo) or entry.startswith(f"{repo}{os.sep}")
        if not inside or Path(entry).is_relative_to(sys.prefix):  # an in-repo venv is not cloned
            return entry
        return f"{clone}{entry[len(str(repo)):]}"

    return {k: os.pathsep.join(map(move, v.split(os.pathsep))) for k, v in ci_env().items()
            if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")}


def base_results(repo: Path, base: str, failed: list[str], work: Path) -> dict[str, str | None]:
    """Rerun the failed node ids in a clone of the repo at the merge base."""
    clone = work / "base"
    try:
        sha = git(repo, "merge-base", base, "HEAD").strip()
        for cmd in (["git", "clone", "-q", "--shared", "--no-checkout", str(repo), str(clone)],
                    ["git", "-C", str(clone), "checkout", "-q", "--detach", sha]):
            proc = _run(cmd, repo, env=ci_env())
            if proc.returncode != 0:
                raise Unproven(f"cannot build the base copy: {proc.stderr.strip()}")
        files = sorted({f for f in (i.split("::")[0] for i in failed) if (clone / f).is_file()})
        if not files:
            return {}
        atomic_io.atomic_write_json(work / "only.json", failed)
        env = {**_base_env(repo, clone), "VNX_PRE_PUSH_ONLY": str(work / "only.json")}
        proc, xml = _pytest(clone, files, work, env)
    except BadInput as exc:
        raise Unproven(f"cannot build the base copy: {exc}") from exc
    except StepTimeout as exc:
        raise Unproven(f"base run: timeout (limit {step_timeout():g}s via {STEP_TIMEOUT_ENV})") from exc
    if proc.returncode not in (0, 1, 5):  # 5: none of the ids exists on the base
        raise Unproven(f"base run: pytest exit {proc.returncode}: {(proc.stdout + proc.stderr).strip()[-600:]}")
    results = junit_results(xml)
    if proc.returncode == 1 and all(text is None for text in results.values()):
        raise Unproven("base run: pytest exit 1 but the junit XML names no failing test")
    return results


def _judge_red(repo: Path, base: str, code: int, xml: Path, work: Path, pre_existing: list[str],
               failures: list[str]) -> bool:
    """True only when every head failure is proven red on the merge base too."""
    if code != 1:
        raise Unproven(f"pytest exit {code} is not a plain test failure")
    failed = {nodeid: text for nodeid, text in junit_results(xml).items() if text is not None}
    if not failed:
        raise Unproven("the junit XML names no failing test")
    on_base = base_results(repo, base, sorted(failed), work)
    new = [i for i in sorted(failed) if on_base.get(i) is None]
    pre_existing.extend(i for i in sorted(failed) if on_base.get(i) is not None)
    if not new:
        for nodeid in pre_existing:
            print(f"  pre-existing (also fails on the base): {nodeid}")
        print(f"[ok] tests: {len(pre_existing)} failure(s), all red on the base too")
        return True
    failures.extend(failed[nodeid] for nodeid in new)
    for nodeid in new:
        print("\n".join(failed[nodeid].rstrip().splitlines()[-15:]))
    print(f"[RED] tests: {len(new)} failure(s) new on the head, {len(pre_existing)} also red on the base")
    for nodeid in new:
        why = "passes or is skipped on the base" if nodeid in on_base else "did not run on the base: new or renamed"
        print(f"  new on head ({why}): {nodeid}")
    return False


def step_tests(repo: Path, base: str, touched: list[str], pre_existing: list[str],
               failures: list[str] | None = None) -> bool:
    selected = select_tests(repo, touched)
    for test, reasons in selected.items():
        print(f"  selected {test}: {'; '.join(reasons[:3])}")
    for path in touched:
        covered = any(f"[{path}]" in r for rs in selected.values() for r in rs)
        if path.startswith("scripts/") and path.endswith(".py") and not covered:
            print(f"  no test selects {path}")
    if not selected:
        print("[ok] tests: nothing selected")
        return True
    with tempfile.TemporaryDirectory(prefix="vnx-pre-push-") as tmp:  # removed on every outcome
        work = Path(tmp)
        shutil.copy(Path(__file__).with_name(f"{NODEID_PLUGIN}.py"), work)
        proc, xml = _pytest(repo, list(selected), work, ci_env())
        if proc.returncode == 0:
            print(f"[ok] tests: {len(selected)} file(s) green")
            return True
        try:
            failures = [] if failures is None else failures
            return _judge_red(repo, base, proc.returncode, xml, work, pre_existing, failures)
        except (Unproven, OSError) as exc:
            print((proc.stdout + proc.stderr).rstrip()[-6000:])
            print(f"[RED] tests: pytest exit {proc.returncode}, no base comparison: {exc}")
            return False


def run_default(repo: Path, base: str, touched: list[str], pre_existing: list[str], red: list) -> bool:
    failures: list[str] = []
    results = [
        guarded("compile", lambda: step_compile(repo, touched), red),
        guarded("lint patterns", lambda: step_lint(repo, base, touched), red),
        guarded("ratchet", lambda: step_ratchet(repo, base), red),
        guarded("tests", lambda: step_tests(repo, base, touched, pre_existing, failures), red, failures),
    ]
    return all(results)


def _echo(sink) -> None:
    """Print what the plug-in command wrote, so the record holds it; an unreadable capture is said, not dropped."""
    try:
        sink.seek(0)
        text = sink.read().decode("utf-8", "replace")
    except OSError as exc:
        print(f"pre-push check: cannot read the pre_push_command output: {exc}")
        return
    if text:
        print(text.rstrip("\n"))


def run_plugin(repo: Path, command: str) -> int:
    """Run ``pre_push_command``; its exit code decides. stdout and stderr go to one temp file, not to a
    pipe: a child the command leaves behind cannot hold the check open, and a timeout keeps the output."""
    print(f"pre-push check: running pre_push_command: {command}")
    limit = step_timeout()
    with tempfile.TemporaryFile(mode="a+b") as sink:
        try:
            code = subprocess.run(
                command, shell=True, cwd=repo, timeout=limit, env=command_env(),
                stdout=sink, stderr=subprocess.STDOUT,
            ).returncode
        except subprocess.TimeoutExpired:
            code = None
        _echo(sink)
    if code == 0:
        print("pre-push check: GREEN")
        return 0
    if code is None:
        print(f"[RED] pre_push_command: timeout (reason: timeout, limit {limit:g}s via {STEP_TIMEOUT_ENV})")
    else:
        print(f"pre-push command exited {code}")
    print(RED_TAIL)
    return 1


def run_check(repo: Path, base: str, pre_existing: list[str], red: list, command: str = "") -> int:
    command = command if command.strip() else read_config_command(repo)
    if command:
        return 0 if guarded("pre_push_command", lambda: run_plugin(repo, command) == 0, red) else 1
    if not (repo / FABRIC_MARKER).is_file():
        print(NO_COMMAND)
        return 0
    touched = touched_files(repo, base)
    print(f"pre-push check: {len(touched)} touched file(s) against {base}")
    if run_default(repo, base, touched, pre_existing, red):
        print("pre-push check: GREEN")
        return 0
    print(RED_TAIL)
    return 1


class _Tee(io.StringIO):  # writes through to stdout and keeps a copy for the record
    def __init__(self, out) -> None:
        super().__init__()
        self._out = out

    def write(self, text: str) -> int:
        kept = super().write(text)  # first: the record keeps the text whatever the console does
        try:
            self._out.write(text)
        except UnicodeEncodeError:  # a console that cannot encode the command's output must not kill the record
            self._out.write(text.encode("ascii", "backslashreplace").decode("ascii"))
        return kept


def _dirty(repo: Path) -> bool:
    """True unless git status proves the worktree is clean (the report dirs are not content)."""
    excl = [f":(exclude){p}" for p in RECORD_IGNORED]
    proc = subprocess.run(["git", "-C", str(repo), "status", "--porcelain", "--untracked-files=all", "--", ".", *excl],
                          capture_output=True, text=True)
    return proc.returncode != 0 or bool(proc.stdout.strip())


def record_lines(output: str) -> list[str]:
    """The last 60 output lines, secret-masked, then capped to 8 KB (the tail is what the check showed last)."""
    lines = secret_patterns.mask(output).splitlines()[-RECORD_MAX_LINES:]
    while lines and len("\n".join(lines).encode("utf-8")) > RECORD_MAX_BYTES:
        lines.pop(0)
    return lines


def _checked(repo: Path, base: str, record: Path | None, command: str = "") -> int:
    tee = _Tee(sys.stdout)
    pre_existing: list[str] = []
    red: list[tuple[str, bool]] = []
    with contextlib.redirect_stdout(tee):
        code = run_check(repo, base, pre_existing, red, command)
    if record is None:
        return code
    output = tee.getvalue()
    if code != 0:
        verdict = "red"
    elif _dirty(repo):
        verdict = "dirty"
    else:
        # the whole output, not one line of it: a command may print the same words
        verdict = "no_command" if output.splitlines() == [NO_COMMAND] else "green"
    try:
        atomic_io.atomic_write_json(record, {
            "schema": "vnx-pre-push-record/1", "head_sha": git(repo, "rev-parse", "HEAD").strip(),
            "tree": git(repo, "rev-parse", "HEAD^{tree}").strip(), "verdict": verdict,
            "lines": record_lines(output) if verdict == "red" else [],
            "pre_existing": record_lines("\n".join(pre_existing)),
            **({"cause": red_cause(red)} if verdict == "red" else {}),
        })
    except OSError as exc:
        raise BadInput(f"cannot write record {record}: {exc}") from exc
    return code


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):
        self.exit(2, f"{self.prog}: error: {message}\n")


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(description="Run what CI would run on the touched files.")
    parser.add_argument("--base", default="origin/main", help="base ref (default origin/main)")
    parser.add_argument("--repo", default=".", help="repository directory (default .)")
    parser.add_argument("--record", default=None, help="write a JSON record of the result to this path")
    parser.add_argument("--command", default="", help="run this in the place of pre_push_command (empty: no option)")
    args = parser.parse_args(argv)
    record = Path(args.record).resolve() if args.record else None
    if record is not None:
        try:
            record.unlink(missing_ok=True)  # a run that dies must leave no old record
        except OSError as exc:
            print(f"pre-push check: bad input: cannot remove old record {record}: {exc}", file=sys.stderr)
            return 2
    repo = Path(args.repo).resolve()
    try:
        if not repo.is_dir():
            raise BadInput(f"not a directory: {repo}")
        repo = Path(git(repo, "rev-parse", "--show-toplevel").strip())
        git(repo, "rev-parse", "--verify", "--quiet", f"{args.base}^{{commit}}")
        return _checked(repo, args.base, record, args.command)
    except BadInput as exc:
        print(f"pre-push check: bad input: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
