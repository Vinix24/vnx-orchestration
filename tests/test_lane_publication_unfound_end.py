"""OI-3418: a value without a findable end counts only when an added line lies in its scanned range.

Every secret-shaped sample is built from parts at runtime, so this file holds no matching value.
"""
import subprocess
import sys
from contextlib import nullcontext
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


@pytest.mark.parametrize("added,detail", [
    ({10}, "doc.md: secret_assignment (value without a found end on line 2)"),
    ({1}, "doc.md: secret_assignment"),
    ({1, 10}, "doc.md: secret_assignment"),
], ids=["old_value", "added_line", "both"])
def test_the_detail_names_the_line_of_the_old_value(monkeypatch, added, detail):
    monkeypatch.setattr(lp, "_trusted_bare", lambda wt: nullcontext(({}, "", "", "")))
    monkeypatch.setattr(lp, "_published_range", lambda *a: ([], None, ""))
    monkeypatch.setattr(lp, "_pushed_texts", lambda *a: [("doc.md", "prose\n" + OLD + FILLER, added)])
    out = lp.find_published_secrets(Path("."), "base", "head", "t", "b", "ref")
    assert out == ("secret_in_publication", detail)


LITERAL = NAME + "=" + "q7Rm2xKp" * 3 + "\n"
SPLIT = NAME + "=" + "(\n'" + "q7Rm2xKp" * 3 + "')\n"  # a found end, one line below the start


@pytest.mark.parametrize("text,added,named", [
    (NAME + "=" + "str(]\n" + OLD + FILLER, {10}, {"secret_assignment": 1}),
    (OLD + "prose\n" * 9 + LITERAL, {10}, {}),
    (SPLIT, {1}, {}),
], ids=["first_of_two_old_values", "old_value_and_added_literal", "found_end_on_the_added_line"])
def test_which_hit_names_an_old_line(text, added, named):
    unfound = {}
    assert lp._hit_names(text, added, unfound) == HIT
    assert unfound == named


@pytest.mark.parametrize("slow,reason", [
    ("config", "push_url_check_timeout"),
    ("ls-remote", "ls_remote_timeout"),
    ("fetch", "main_object_timeout"),
])
def test_each_timeout_names_its_own_call(monkeypatch, slow, reason):
    def run(*args, **kwargs):
        if slow in args or slow in args[0]:
            raise subprocess.TimeoutExpired("git", 1)
        return subprocess.CompletedProcess(args, 1, "", "")

    monkeypatch.setattr(lp, "_git", run)
    monkeypatch.setattr(lp.subprocess, "run", run)
    if slow != "config":
        monkeypatch.setattr(lp, "_push_goes_elsewhere", lambda *a: "")
    if slow == "fetch":
        monkeypatch.setattr(lp, "_ls_remote", lambda *a: ("a" * 40 + "\trefs/heads/main\n", ""))
    assert lp._remote_state({}, ".", "ssh://host.invalid/r.git")[:2] == (None, reason)


def test_the_changelog_of_this_repository():
    text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert lp._hit_names(text, {0}) == []
