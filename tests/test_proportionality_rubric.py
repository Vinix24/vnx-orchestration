"""Tests for proportionality_rubric.risk_classes — the reader the worker footer uses."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))

import proportionality_rubric

CODES = [*(f"T{i}" for i in range(1, 9)), *(f"O{i}" for i in range(1, 7))]


def _table(codes: list[str], empty: str = "") -> str:
    return "".join(f"| {code} — {' ' if code == empty else 'name ' + code} | x |\n" for code in codes)


def _use_skill(monkeypatch, tmp_path: Path, content: bytes) -> Path:
    path = tmp_path / "SKILL.md"
    path.write_bytes(content)
    monkeypatch.setattr(proportionality_rubric, "_SKILL_PATH", path)
    return path


def test_real_skill_file_gives_t1_to_t8_in_order():
    classes = proportionality_rubric.risk_classes()
    assert [code for code, _ in classes] == CODES[:8]
    assert all(name and name == name.strip() for _, name in classes)
    assert classes[0] == ("T1", "Double action")


def test_complete_temp_table_is_accepted(monkeypatch, tmp_path):
    _use_skill(monkeypatch, tmp_path, _table(CODES).encode())
    assert proportionality_rubric.risk_classes() == [(c, f"name {c}") for c in CODES[:8]]


@pytest.mark.parametrize(
    "content",
    [
        _table([c for c in CODES if c != "T4"]),
        _table(["T2", "T1", *CODES[2:]]),
        _table([*CODES, "T1"]),
        _table(CODES[:8]),
        _table(CODES, empty="T3"),
        "",
    ],
    ids=["missing-t-row", "out-of-order", "duplicate", "no-o-rows", "empty-name", "empty-file"],
)
def test_incomplete_table_raises_naming_the_path(monkeypatch, tmp_path, content):
    path = _use_skill(monkeypatch, tmp_path, content.encode())
    with pytest.raises(proportionality_rubric.ProportionalityRubricError) as excinfo:
        proportionality_rubric.risk_classes()
    assert str(path) in str(excinfo.value)


@pytest.mark.parametrize("content", [None, b"\xff\xfe\x00"], ids=["missing-file", "not-utf8"])
def test_unreadable_file_raises_naming_the_path(monkeypatch, tmp_path, content):
    path = tmp_path / "SKILL.md"
    if content is not None:
        path.write_bytes(content)
    monkeypatch.setattr(proportionality_rubric, "_SKILL_PATH", path)
    with pytest.raises(proportionality_rubric.ProportionalityRubricError) as excinfo:
        proportionality_rubric.risk_classes()
    assert str(path) in str(excinfo.value)


@pytest.mark.parametrize(
    ("code", "phrase"),
    [
        ("T3", "an unknown outcome: check it before sending again"),
        ("T3", "stays in a list an operator reads"),
        ("T3", "never ends in a final state on its own"),
        ("T6", "not running at all is reported to a person"),
        ("T6", "empty or stale source is not a success"),
        ("T7", "literal action the user is shown, on a clean installation"),
    ],
)
def test_real_skill_row_keeps_its_minimum_mechanism_sentence(code, phrase):
    lines = proportionality_rubric._SKILL_PATH.read_text(encoding="utf-8").splitlines()
    row = next(line for line in lines if line.startswith(f"| {code} — "))
    assert phrase in row.split(" | ")[2]
