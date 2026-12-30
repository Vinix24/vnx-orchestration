"""OI-3780: a fake process in a test has a pid that cannot exist.

A pid up to 4194304 (the highest `pid_max` of 64-bit Linux) may belong to a real
process, so code under test that calls `os.getpgid` or `os.kill` on it can signal
a stranger or the group of the test run itself. 0 and 1 are left alone: a test
that uses them is about the own group or about init.

The guard reads one file at a time and literal numbers only. It does not see a
number held in a variable or computed, a helper defined in another file or called
under another name, `**kwargs`, `configure_mock`, `setattr`, `pid.return_value`,
or a `pid=` to any other callable (`SimpleNamespace`, `Mock` under an alias).
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent
HIGHEST_REAL_PID = 4194304
RULE = f"a fake pid must be above {HIGHEST_REAL_PID}, where no process can exist (0 and 1 are left alone)"
MOCK_NAMES = {"Mock", "MagicMock", "AsyncMock"}


def _pairs(target: ast.expr, value: ast.expr):
    """Each (target, value) of an assignment, with tuple unpacking taken apart."""
    sequence = (ast.Tuple, ast.List)
    if isinstance(target, sequence) and isinstance(value, sequence):
        for one_target, one_value in zip(target.elts, value.elts):
            yield from _pairs(one_target, one_value)
    else:
        yield target, value


def _assignments(node: ast.AST):
    if isinstance(node, ast.Assign):
        for target in node.targets:
            yield from _pairs(target, node.value)
    elif isinstance(node, ast.AnnAssign) and node.value is not None:
        yield from _pairs(node.target, node.value)


def _can_exist(value: ast.expr) -> bool:
    return isinstance(value, ast.Constant) and type(value.value) is int and 2 <= value.value <= HIGHEST_REAL_PID


def _called_name(call: ast.Call) -> str | None:
    """`f` for both `f(...)` and `anything.f(...)`."""
    return getattr(call.func, "id", getattr(call.func, "attr", None))


def _mock_pid_values(node: ast.AST):
    """The value of each `pid=` keyword of a mock constructor call."""
    if isinstance(node, ast.Call) and _called_name(node) in MOCK_NAMES:
        yield from (keyword.value for keyword in node.keywords if keyword.arg == "pid")


def _pid_parameters(function: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    """The names that the function puts into the pid of a fake process."""
    used = []
    for node in ast.walk(function):
        used.extend(_mock_pid_values(node))
        for target, value in _assignments(node):
            if isinstance(target, ast.Attribute) and target.attr == "pid":
                used.append(value)
    arguments = function.args
    declared = arguments.posonlyargs + arguments.args + arguments.kwonlyargs
    return {value.id for value in used if isinstance(value, ast.Name)} & {one.arg for one in declared}


def _helper_values(function: ast.FunctionDef | ast.AsyncFunctionDef, called_as: str, calls: list[ast.Call]):
    """The default of each pid parameter, and what the calls in this file give it."""
    names = _pid_parameters(function)
    if not names:
        return
    arguments = function.args
    positional = [one.arg for one in arguments.posonlyargs + arguments.args]
    defaults = list(zip(positional[::-1], arguments.defaults[::-1]))
    defaults += [(one.arg, value) for one, value in zip(arguments.kwonlyargs, arguments.kw_defaults)]
    yield from (value for name, value in defaults if name in names and value is not None)
    if positional[:1] in (["self"], ["cls"]):
        positional = positional[1:]
    for call in calls:
        if _called_name(call) == called_as:
            yield from (keyword.value for keyword in call.keywords if keyword.arg in names)
            yield from (value for name, value in zip(positional, call.args) if name in names)


def find_real_looking_pids(source: str, filename: str) -> list[str]:
    """`file:line: number, rule` for every fake pid that could be a real one.

    A file that does not parse raises SyntaxError: it is never reported as clean.
    """
    found = set()
    nodes = list(ast.walk(ast.parse(source, filename=filename)))
    calls = [node for node in nodes if isinstance(node, ast.Call)]
    for node in nodes:
        values = list(_mock_pid_values(node))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            values.extend(_helper_values(node, node.name, calls))
        found.update((value.lineno, value.value) for value in values if _can_exist(value))
        for target, value in _assignments(node):
            if isinstance(target, ast.Attribute) and target.attr == "pid" and _can_exist(value):
                found.add((value.lineno, value.value))
        if isinstance(node, ast.ClassDef):
            for statement in node.body:
                if isinstance(statement, ast.FunctionDef) and statement.name == "__init__":
                    values = _helper_values(statement, node.name, calls)
                    found.update((value.lineno, value.value) for value in values if _can_exist(value))
                for target, value in _assignments(statement):
                    if isinstance(target, ast.Name) and target.id == "pid" and _can_exist(value):
                        found.add((value.lineno, value.value))
    return [f"{filename}:{line}: pid {number}: {RULE}" for line, number in sorted(found)]


def test_no_test_file_gives_a_fake_process_a_pid_that_can_exist():
    files = sorted(TESTS_DIR.rglob("*.py"))
    assert Path(__file__).resolve() in files
    found = [
        line
        for path in files
        for line in find_real_looking_pids(
            path.read_text(encoding="utf-8"), str(path.relative_to(TESTS_DIR.parent))
        )
    ]
    assert not found, "\n".join(found)


@pytest.mark.parametrize(
    "source, line",
    [
        ("proc.pid = 2\n", 1),
        ("proc.pid = 4194304\n", 1),
        ("proc.pid: int = 88888\n", 1),
        ("a = proc.pid = 99\n", 1),
        ("code, proc.pid = 0, 77777\n", 1),
        ("class Proc:\n    pid = 9999\n", 2),
        ("class Proc:\n    pid: int = 9999\n", 2),
        ("proc = mock.MagicMock(pid=500)\n", 1),
        ("def make(pid=500):\n    proc.pid = pid\n", 1),
        ("def make(pid):\n    proc.pid = pid\nmake(\n    pid=500,\n)\n", 4),
        ("class T:\n    def make(self, code, pid):\n        self.p.pid = pid\n    x = self.make(0, 500)\n", 4),
        ("def make(*, number):\n    return AsyncMock(pid=number)\nmake(number=500)\n", 3),
        ("class P:\n    def __init__(self, pid):\n        self.pid = pid\nP(500)\n", 4),
        ("async def make(*, pid=500):\n    proc.pid = pid\n", 1),
    ],
)
def test_the_check_refuses_a_pid_that_can_exist(source, line):
    found = find_real_looking_pids(source, "bad.py")
    assert len(found) == 1
    assert found[0].startswith(f"bad.py:{line}: pid ")
    assert RULE in found[0]


def test_the_check_passes_pids_that_cannot_exist_and_the_own_group_values():
    good = (
        "proc.pid = 4194305\nproc.pid = 0\nproc.pid = 1\nproc.pid = os.getpid()\n"
        "pid = 500\nspawn(pid=500)\nclass Proc:\n    pid = 4288888\n"
        "def make(pid):\n    proc.pid = pid\nmake(4200500)\n"
        "def row(pid=500):\n    return {'pid': pid}\nrow(500)\n"
    )
    assert find_real_looking_pids(good, "good.py") == []


def test_the_check_does_not_call_an_unreadable_file_clean():
    with pytest.raises(SyntaxError):
        find_real_looking_pids("proc.pid = (\n", "broken.py")
