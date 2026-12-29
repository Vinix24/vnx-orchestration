"""OI-3780: a fake process in a test has a pid that cannot exist.

A pid up to 4194304 (the highest `pid_max` of 64-bit Linux) may belong to a real
process, so code under test that calls `os.getpgid` or `os.kill` on it can signal
a stranger or the group of the test run itself.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent
HIGHEST_REAL_PID = 4194304
RULE = f"a fake pid must be above {HIGHEST_REAL_PID}, where no process can exist (0 and 1 are allowed)"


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


def find_real_looking_pids(source: str, filename: str) -> list[str]:
    """`file:line: number, rule` for every fake pid that could be a real one.

    A file that does not parse raises SyntaxError: it is never reported as clean.
    """
    found = set()
    for node in ast.walk(ast.parse(source, filename=filename)):
        for target, value in _assignments(node):
            if isinstance(target, ast.Attribute) and target.attr == "pid" and _can_exist(value):
                found.add((value.lineno, value.value))
        if isinstance(node, ast.ClassDef):
            for statement in node.body:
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
    )
    assert find_real_looking_pids(good, "good.py") == []


def test_the_check_does_not_call_an_unreadable_file_clean():
    with pytest.raises(SyntaxError):
        find_real_looking_pids("proc.pid = (\n", "broken.py")
