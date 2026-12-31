"""Tests for scripts/ci/check_docs_coverage.py: a new name needs a line in the docs."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "ci" / "check_docs_coverage.py"
BIN = 'main() {\n  case "$cmd" in\n    old)\n      case "$1" in\n        inner) ;;\n      esac\n      ;;\n%s    *)\n      ;;\n  esac\n}\n'
CLI = """import argparse
def main():
    parser = argparse.ArgumentParser()
    subs = parser.add_subparsers()
    subs.add_parser("installed")
%s    parser.parse_args()
"""
REG = "CONFIG_REGISTRY = dict.fromkeys(%r)\n"
BASE = {"bin/vnx": BIN % "", "vnx_cli/__init__.py": "", "vnx_cli/main.py": CLI % "",
        "scripts/lib/config_registry.py": REG % ["VNX_OLD"],
        "README.md": "`vnx old` and `vnx installed`\n"}
NEW = {"bin/vnx": BIN % "    fresh)\n      ;;\n", "vnx_cli/main.py": CLI % '    subs.add_parser("extra").add_subparsers().add_parser("deep")\n',
       "scripts/lib/config_registry.py": REG % ["VNX_OLD", "VNX_NEW"]}


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True)


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, body in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    _git(root, "add", "-A")


def _run(root: Path, *args: str):
    return subprocess.run([sys.executable, "-B", str(SCRIPT), "--root", str(root), *args], capture_output=True, text=True)


def _change(root: Path, change: dict[str, str], base=BASE, args=("--base", "HEAD")):
    root.mkdir(exist_ok=True)
    _git(root, "init", "-q")
    _write(root, base)
    _git(root, "commit", "-qm", "base")
    _write(root, change)
    return _run(root, *args)


def test_new_names_without_a_line_are_refused_and_an_old_one_is_counted(tmp_path):
    done = _change(tmp_path, NEW)
    assert done.returncode == 1, done.stderr
    for line in ("new command without a line in the docs: vnx fresh (defined in bin/vnx:8)", "vnx extra (defined in vnx_cli/main.py:6)", "vnx extra deep (defined in vnx_cli/main.py:6)",
                 "new setting without a line in the docs: VNX_NEW (defined in scripts/lib/config_registry.py)",
                 "base uncovered: commands 0, settings 1", "head uncovered: commands 3, settings 2"):
        assert line in done.stdout
    assert "inner" not in done.stdout and "VNX_OLD" not in done.stdout
    done = _run(tmp_path)  # without a base it only counts
    assert done.returncode == 0 and "head uncovered: commands 3, settings 2" in done.stdout


@pytest.mark.parametrize("path,doc,code", [
    ("docs/a.md", "`vnx fresh`, `bin/vnx extra deep`\n\n```bash\nexport VNX_NEW=1\n```\n", 0),
    ("docs/a.md", "vnx fresh, vnx extra and VNX_NEW in running text\n", 1),
    ("docs/a.md", "`vnx freshness` `vnx extra-x` `VNX_NEWER`\n", 1),
    ("docs/a.md", "`fresh` `extra` `VNX_NEW`\n", 1),
    ("docs/archive/a.md", "`vnx fresh` `vnx extra` `VNX_NEW`\n", 1),
])
def test_only_code_marks_in_a_living_document_cover(tmp_path, path, doc, code):
    done = _change(tmp_path, {**NEW, path: doc})
    assert done.returncode == code, done.stdout + done.stderr


def test_a_removed_line_is_refused_and_a_removed_command_is_not(tmp_path):
    done = _change(tmp_path, {"README.md": "`vnx old`\n"})
    assert done.returncode == 1 and "lost its line: command" in done.stdout
    done = _change(tmp_path / "b", {"bin/vnx": BIN % ""}, base={**BASE, **NEW})
    assert done.returncode == 0, done.stdout + done.stderr


@pytest.mark.parametrize("change,args,message", [
    ({}, ("--base", "no-such-commit"), "rev-parse"),
    ({"scripts/lib/config_registry.py": "import no_such_module\n"}, (), "names of registry"),
    ({"vnx_cli/main.py": "def main(:\n"}, (), "names of vnx_cli"),
    ({"bin/vnx": "echo\n"}, (), "no complete"), ({}, ("--names", "absent.txt"), "--names must be a file"),
])
def test_what_cannot_be_checked_is_exit_2(tmp_path, change, args, message):
    done = _change(tmp_path, change, args=args)
    assert done.returncode == 2 and message in done.stderr, done.stderr


def test_another_project_needs_names_and_zero_names_is_exit_2(tmp_path):
    done = _change(tmp_path, {"names.txt": "\n"}, base={"README.md": "x\n"}, args=())
    assert done.returncode == 2 and "no registry" in done.stderr
    done = _run(tmp_path, "--names", "names.txt")
    assert done.returncode == 2 and "zero names" in done.stderr
    _write(tmp_path, {"names.txt": "OTHER_KEY\n"})
    done = _run(tmp_path, "--names", "names.txt", "--base", "HEAD")
    assert done.returncode == 1 and "OTHER_KEY (defined in names.txt:1)" in done.stdout


def test_this_repository_lists_its_names():
    sys.path.insert(0, str(SCRIPT.parent))
    import check_docs_coverage as mod
    names = mod.list_names(ROOT, None)
    assert "dispatch" in names["command"] and "dispatch-agent" in names["command"]
    assert "VNX_WORKTREE_ROOT" in names["setting"]
