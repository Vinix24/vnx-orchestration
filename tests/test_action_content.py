"""action_content (ADR-118 decision 3): the vectors, one changed character, and refusals without content."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))

import action_content as ac

VECTORS = json.loads((Path(__file__).parent / "data" / "action_content_vectors.json").read_text(encoding="utf-8"))
BY_NAME = {case["name"]: case for case in VECTORS["cases"]}
ADR, FULL, NOOP = (BY_NAME[name]["content"] for name in ("adr", "full", "noop"))
INVALID, MARK = "content_invalid", "zqmarker"


def refusal(call, *args):
    """The refusal of ``call``; no text on it or on what it came from holds the marker."""
    with pytest.raises(ac.ActionRefused) as caught:
        call(*args)
    chain = [caught.value]
    for error in chain:  # grows while it runs
        chain += [other for other in (error.__cause__, error.__context__) if other is not None]
        assert MARK not in f"{error} {error!r} {vars(error)}"
    return caught.value


@pytest.mark.parametrize("case", VECTORS["cases"], ids=lambda case: case["name"])
def test_case_vector(case):
    if "sha256" in case:
        assert ac.sha256(case["content"]) == case["sha256"]
    elif "raw" in case:
        assert refusal(ac.parse, case["raw"].encode("utf-8")).code == case["code"]
    else:
        assert refusal(ac.canonical, case["content"]).code == case["code"]


@pytest.mark.parametrize("case", VECTORS["read_backs"], ids=lambda case: case["name"])
def test_read_back_vector(case):
    assert ac.differs_in(case["approved"], case["read_back"]) == tuple(case["differs_in"])
    assert case["differs_in"] or ac.canonical(case["approved"]) == ac.canonical(case["read_back"])


def test_the_file_has_its_fixed_form():
    assert ac.sha256(ADR).startswith("a407cff97d19") and list(VECTORS) == ["cases", "read_backs"]
    forms = [{"name", "content", "sha256"}, {"name", "content", "code"}, {"name", "raw", "code"}]
    assert all(set(case) in forms for case in VECTORS["cases"])
    assert all(set(case) == {"name", "approved", "read_back", "differs_in"} for case in VECTORS["read_backs"])
    assert len(BY_NAME) == len(VECTORS["cases"])


def test_escaping_is_that_of_the_adr():
    short = {"\b": r"\b", "\t": r"\t", "\n": r"\n", "\f": r"\f", "\r": r"\r", '"': r"\"", "\\": r"\\"}
    for char in [chr(code) for code in range(0x20)] + list('"\\/\x7f\u2028\u2029'):
        want = short.get(char) or (f"\\u00{ord(char):02x}" if char < " " else char)
        got = ac.canonical({"content_schema": "noop/1", "note": f"x{char}x"})
        assert got == f'{{"content_schema":"noop/1","note":"x{want}x"}}'.encode("utf-8"), hex(ord(char))


def test_one_changed_character_changes_the_hash():
    base = ac.sha256(FULL)
    spots = [(name, index, at, char) for name, value in FULL.items()
             for index, part in enumerate(value if isinstance(value, list) else [value]) for at, char in enumerate(part)]
    assert {spot[0] for spot in spots} == set(FULL) - {"attachments"}
    for name, index, at, char in spots:
        value, listed = FULL[name], isinstance(FULL[name], list)
        for new in {"x" if char != "x" else "y", char.swapcase()} - {char}:
            part = value[index] if listed else value
            text = part[:at] + new + part[at + 1:]
            changed = {**FULL, name: [*value[:index], text, *value[index + 1:]] if listed else text}
            same = listed and new == char.swapcase()
            assert ac.differs_in(FULL, changed) == (() if same else (name,))
            if name == "content_schema" or (listed and char == "@"):
                assert refusal(ac.sha256, changed).code == INVALID
            else:
                assert (ac.sha256(changed) == base) is same, (name, index, at)


@pytest.mark.parametrize("base", [ADR, NOOP], ids=["mail", "noop"])
def test_wrong_missing_and_extra_fields(base):
    for name in base:
        for value in [7, 1.5, True, {}, (), b"a", "\ud800"] + [None] * (name not in ("thread_id", "last_message_id")):
            error = refusal(ac.canonical, {**base, name: value})
            assert (error.code, error.field) == (INVALID, name), (name, value)
            assert ac.differs_in(base, {**base, name: value}) == (name,)
        rest = {other: value for other, value in base.items() if other != name}
        assert ac.differs_in(base, rest) == (name,) and refusal(ac.differs_in, rest, base).field == name
        assert refusal(ac.canonical, {**base, name + "x": base[name]}).code == INVALID
    for content in (None, [], "x", {**base, 1: "x"}):
        assert refusal(ac.canonical, content).code == INVALID and set(ac.differs_in(base, content)) == set(base)


def test_canonical_is_stable_on_its_own_output():
    forms = {case["name"]: ac.canonical(case["content"]) for case in VECTORS["cases"] if "sha256" in case}
    moved = [name for name, form in forms.items() if ac.canonical(ac.parse(form)) != form]
    # W plus a ring has no composed form, w plus a ring has one: the ADR puts NFC before the lower case.
    assert moved == ["lower case after NFC is not composed again"]


def test_a_subclass_is_judged_by_its_content():
    class Text(str):
        __str__ = lambda self: "other"

    class Fields(dict):
        items = lambda self: [("note", "other")]

    plain = Fields({Text(name): Text(value) if isinstance(value, str) else value for name, value in ADR.items()})
    assert ac.canonical(plain) == ac.canonical(ADR)


def test_no_refusal_holds_content():
    marked = {name: [MARK + "@example.org"] if isinstance(value, list) else MARK for name, value in FULL.items()}
    marked |= {"content_schema": "mail/1", "attachments": []}
    for change in ({"content_schema": MARK}, {"to": [MARK]}, {"cc": [MARK]}, {"bcc": [MARK]}, {"subject": MARK + "\n"}, {MARK: MARK},
                   {"text": MARK + "\ud800"}, {"attachments": [MARK]}, {"attachments": MARK}, {"thread_id": None}):
        refusal(ac.canonical, {**marked, **change})
    deep = 100_000
    for data in (b'{"note":"zqmarker\xff"}', b'{"zqmarker":"zqmarker"', b'{"zqmarker":"\\ud800"}', b'{"zqmarker":1,"a":2}',
                 b'{"zqmarker":' + b"9" * 5000 + b"}", b'{"zqmarker":"","zqmarker":""}', b'\xef\xbb\xbf{"a":"zqmarker"}',
                 b'{"a":' * deep + b'"zqmarker"' + b"}" * deep, MARK, None):
        assert refusal(ac.parse, data).code == INVALID
