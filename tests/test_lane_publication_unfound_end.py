"""OI-3418: a value without a findable end counts only when an added line lies in its scanned range.

Every secret-shaped sample is built from parts at runtime, so this file holds no matching value.
"""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "lib"))

import lane_publication as lp

NAME = "API_" + "KEY"
OLD = "- the form `" + NAME + "=" + "` is described here\n"
FILLER = "prose\n" * 80
HIT = ["secret_assignment"]


def test_an_added_line_past_the_line_bound_publishes():
    assert lp._hit_names(OLD + FILLER, {lp.VALUE_MAX_LINES + 1}) == []


@pytest.mark.parametrize("line", [10, lp.VALUE_MAX_LINES])
def test_an_added_line_inside_the_line_bound_refuses(line):
    assert lp._hit_names(OLD + FILLER, {line}) == HIT


def test_the_line_itself_added_refuses():
    assert lp._hit_names(OLD + FILLER, {0}) == HIT


@pytest.mark.parametrize("line,expected", [(20, HIT), (70, [])], ids=["inside", "outside"])
def test_an_unmatched_bracket_counts_over_the_bound(line, expected):
    text = NAME + "=" + "str(]\n" + FILLER
    assert lp._value_end(text, len(NAME) + 1) is None
    assert lp._hit_names(text, {line}) == expected


@pytest.mark.parametrize("line,expected", [(15, HIT), (30, [])], ids=["inside", "outside"])
def test_the_character_bound(line, expected):
    text = OLD + ("p" * 199 + "\n") * 45  # 4000 characters end on line 20
    assert lp._hit_names(text, {line}) == expected


def test_no_line_information_refuses():
    assert lp._hit_names(OLD + FILLER, None) == HIT


def test_a_literal_added_far_from_the_old_line_refuses():
    literal = NAME + "=" + "q7Rm2xKp" * 3 + "\n"
    assert lp._hit_names(OLD + FILLER + literal, {81}) == HIT


def test_the_changelog_of_this_repository():
    text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert lp._hit_names(text, {0}) == []
