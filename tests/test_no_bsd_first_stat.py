"""No tracked shell file may try the BSD form of ``stat`` first.

GNU ``stat -f`` means "filesystem status", not "format": on Linux it prints
something that is not the requested value, so a ``|| stat -c`` fallback behind
it does not repair the line. Write ``stat -c`` first and ``stat -f`` second.
A line that is deliberately macOS-only carries ``# vnx-stat-ok: <reason>``.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

_FIRST_STAT_CALL = re.compile(r"(?<![\w.$-])stat[ \t]+(?=-)")
# Options that may precede -f, then -f followed by a format (it contains "%").
_BSD_FORMAT = re.compile(
    r"""(?:-[LnqFrsx]+[ \t]+|-t[ \t]*(?:"[^"]*"|'[^']*'|\S+)[ \t]+)*"""
    r"""-[LnqF]*f[ \t]*(?:%|"[^"]*%|'[^']*%)"""
)
_ALLOW_MARKER = re.compile(r"#[ \t]*vnx-stat-ok:[ \t]*\S")
_SHELL_SHEBANG = re.compile(r"#![ \t]*(?:\S*/)?(?:env[ \t]+(?:-S[ \t]+)?)?(?:ba|z)?sh(?:\s|$)")


def is_bsd_first_stat(line: str) -> bool:
    """True when the first ``stat`` call on *line* is ``stat -f <format>``."""
    if line.lstrip().startswith("#") or _ALLOW_MARKER.search(line):
        return False
    call = _FIRST_STAT_CALL.search(line)
    return bool(call and _BSD_FORMAT.match(line, call.end()))


def _tracked_shell_files(root: Path) -> list[Path]:
    listing = subprocess.run(
        ["git", "ls-files", "-z", "--", "*.sh", "*.bash", "*.zsh", "bin/"],
        cwd=root, check=True, capture_output=True, text=True,
    ).stdout
    files = []
    for name in filter(None, listing.split("\0")):
        path = root / name
        if path.suffix not in (".sh", ".bash", ".zsh"):
            first = path.read_text(encoding="utf-8", errors="replace").partition("\n")[0]
            if not _SHELL_SHEBANG.match(first):
                continue
        files.append(path)
    return files


def test_no_tracked_shell_file_has_a_bsd_first_stat() -> None:
    files = _tracked_shell_files(REPO_ROOT)
    # An empty or partial listing would pass without having looked at anything.
    assert REPO_ROOT / "bin" / "vnx" in files
    assert REPO_ROOT / "scripts" / "receipt_processor.sh" in files

    offenders = [
        f"{path.relative_to(REPO_ROOT)}:{number}: {line.strip()}"
        for path in files
        for number, line in enumerate(
            path.read_text(encoding="utf-8", errors="replace").split("\n"), start=1
        )
        if is_bsd_first_stat(line)
    ]
    assert not offenders, (
        "BSD-first `stat` breaks on Linux; write `stat -c` first:\n" + "\n".join(offenders)
    )


@pytest.mark.parametrize(
    "line",
    [
        "stat -f%m x || stat -c%Y x",
        "a=$(stat -f %m x 2>/dev/null)",
        "stat -f '%m' x",
        'stat -f "%Sm" x',
        'stat -f "size %z" x',
        "/usr/bin/stat -L -f %m x",
        "stat -Lf %m x",
        'stat -t "%Y" -f "%Sm" x',
        "stat -f %m x  # vnx-stat-ok:",
    ],
)
def test_matcher_refuses(line: str) -> None:
    assert is_bsd_first_stat(line)


@pytest.mark.parametrize(
    "line",
    [
        "stat -c %Y x || stat -f %m x",
        "# GNU stat -f %m would print",
        "    # stat -f %m",
        "stat -f %m x  # vnx-stat-ok: macOS-only helper",
        "stat -c %Y x",
        "stat -f /var/tmp",
        "git diff --stat -f %m",
    ],
)
def test_matcher_passes(line: str) -> None:
    assert not is_bsd_first_stat(line)


def test_bin_files_are_selected_by_shebang(tmp_path: Path) -> None:
    (tmp_path / "bin").mkdir()
    for name, shebang in (
        ("a", "#!/bin/sh"), ("b", "#!/usr/bin/env bash"), ("c", "#!/bin/zsh -f"),
        ("d", "#!/usr/bin/env python3"), ("e", "no shebang"),
    ):
        (tmp_path / "bin" / name).write_text(shebang + "\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "bin"], cwd=tmp_path, check=True)

    assert [p.name for p in _tracked_shell_files(tmp_path)] == ["a", "b", "c"]


def test_listing_failure_is_not_an_empty_result(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "missing"))

    with pytest.raises(subprocess.CalledProcessError):
        _tracked_shell_files(tmp_path)
