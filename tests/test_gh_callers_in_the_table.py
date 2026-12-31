"""Every start of ``gh`` under ``scripts/`` is in the table of ADR-124, "The callers of GitHub" (decision 5)."""
import ast
import re
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ADR = "docs/governance/decisions/ADR-124-build-without-github.md"
# A shell line starts gh when the word stands where a command stands. A comment line is left out: it starts nothing.
SHELL_START = re.compile(r"(^|[;&|(]|\b(if|then|else|do)\s|!\s)\s*gh\s")


def _starts(path: Path) -> list:
    """The line numbers in ``path`` that start ``gh``."""
    if path.suffix == ".py":
        return [n.lineno for n in ast.walk(ast.parse(path.read_bytes()))
                if isinstance(n, (ast.List, ast.Tuple)) and n.elts
                and isinstance(n.elts[0], ast.Constant) and n.elts[0].value == "gh"]
    lines = path.read_bytes().decode("utf-8", errors="replace").split("\n")
    if path.suffix != ".sh" and not (lines[0].startswith("#!") and "sh" in lines[0]):
        return []
    return [i for i, line in enumerate(lines, 1) if not line.lstrip().startswith("#") and SHELL_START.search(line)]


def _rows(root: Path) -> set:
    """The files the table names. A name that ends in ``/`` is the folder of the names after it in that cell."""
    table = (root / ADR).read_text(encoding="utf-8").split("## The callers of GitHub")[1].split("\n## ")[0]
    named = set()
    for line in table.split("\n"):
        if line.startswith("| `"):
            folder = "scripts/"
            for name in re.findall(r"`([^`]+)`", line.split("|")[1]):
                if name.endswith("/"):
                    folder = name
                else:
                    named.add(folder + name)
    return named


def _problems(root: Path, files: list) -> list:
    rows = _rows(root)
    problems = [f"{name}: in the table, but the file does not exist" for name in sorted(rows)
                if not (root / name).is_file()]
    for name in files:
        if name.startswith("scripts/") and name not in rows:
            problems += [f"{name}:{line}: starts gh and is in no row of {ADR}" for line in _starts(root / name)]
    return problems


def _tracked() -> list:
    return subprocess.run(["git", "ls-files", "scripts", ".github/workflows", ADR], cwd=ROOT, capture_output=True,
                          text=True, check=True).stdout.split("\n")[:-1]


def test_every_start_of_gh_is_in_the_table():
    assert _rows(ROOT), "the table was not read"
    assert _problems(ROOT, _tracked()) == []


def test_a_new_caller_and_a_row_without_a_file_turn_red(tmp_path):
    files = _tracked()
    for name in files:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / name, tmp_path / name)
    before = _problems(tmp_path, files)
    (tmp_path / "scripts" / "new_caller.py").write_text('import subprocess\nsubprocess.run(("gh", "pr"))\n')
    (tmp_path / "scripts" / "new_caller.sh").write_text("# gh in a comment\nif ! gh auth status; then :; fi\n")
    (tmp_path / "scripts" / "gate_runner.py").unlink()
    new = _problems(tmp_path, [f for f in files if f != "scripts/gate_runner.py"]
                    + ["scripts/new_caller.py", "scripts/new_caller.sh"])
    assert [p.split(": ")[0] for p in new if p not in before] == [
        "scripts/gate_runner.py", "scripts/new_caller.py:2", "scripts/new_caller.sh:2"]
