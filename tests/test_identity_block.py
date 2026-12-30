"""identity_block: one row per input value, the exact value it gives, and the keys that must be absent."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))

import identity_block as ib  # noqa: E402
from dispatch_spec import _ID_RE, Provider  # noqa: E402
from providers import model_normalizer, provider_registry  # noqa: E402

ORDER = ["project_id", "dispatch_id", "track_id", "parent_dispatch", "role", "provider", "model", "model_raw"]
GIVEN = {
    "project_id": "proj-a", "dispatch_id": "dlv-1", "track_id": "track-1", "parent_dispatch": "dlv-0",
    "role": "backend-developer", "provider": "claude", "model": "claude-opus-5",
}
FULL = {**GIVEN, "model": "opus-5", "model_raw": "claude-opus-5"}
EMPTY = dict.fromkeys(ORDER[3:], "unknown")
MISSING = object()  # the key must not be in the block
NOT_RECORDED, NONE_GIVEN = "no-track:not-recorded", "no-track:none-given"


@pytest.fixture(autouse=True)
def fresh_normalizer(monkeypatch):
    """Every test builds the tables from the real registry; monkeypatch puts the old ones back."""
    for name in ("_registry_cache", "_alias_cache", "_keys_cache"):
        monkeypatch.setattr(model_normalizer, name, None)


def _again(block):
    """Once more through both functions; a door block without a dispatch id is no start line, so through one."""
    fields = {name: block.get(name) for name in ORDER}
    own = {name: fields[name] for name in ("project_id", "dispatch_id", "provider", "model", "model_raw")}
    door = ib.door_block(**fields)
    if "dispatch_id" not in block and block["track_id"] != "no-track:no-dispatch":
        return [door]
    return [door, ib.later_block(start_line=block, **own)]


def _check(block, field, expected):
    """The exact value, the order of decision 1, and the same block when it goes in again."""
    if expected is MISSING:
        assert field not in block
    else:
        assert block[field] == expected and type(block[field]) is str
    assert [key for key in block if key != "model_unresolved"] == [key for key in ORDER if key in block]
    assert all(list(again.items()) == list(block.items()) for again in _again(block))


# (field, value, from the door, from a start line that holds the value)
SHARED = [
    ("track_id", "track-1", "track-1", "track-1"),
    ("track_id", " track-1\n", "track-1", "track-1"),
    ("track_id", None, NONE_GIVEN, NOT_RECORDED),
    ("track_id", "  ", NONE_GIVEN, NOT_RECORDED),
    *[("track_id", f"no-track:{reason}",) + (f"no-track:{reason}",) * 2 for reason in sorted(ib.NO_TRACK_REASONS)],
    *[("track_id", bad, NOT_RECORDED, NOT_RECORDED) for bad in (
        "no-track:", "no-track:other", "NO-TRACK:NONE-GIVEN", "UNKNOWN", "None", "a b", "../x", "a\nb",
        "x" * 129, ["track-1"], [], 0, 7, False, b"track-1")],
    ("parent_dispatch", "dlv-0", "dlv-0", "dlv-0"),
    ("parent_dispatch", None, "none", "unknown"),
    ("parent_dispatch", " ", "none", "unknown"),
    ("parent_dispatch", "NONE", "none", "none"),
    *[("parent_dispatch", bad, "unknown", "unknown") for bad in ("UNKNOWN", "N/A", "a b", "../x", ["dlv-0"], [], 0, 7)],
    ("role", " architect ", "architect", "architect"),
    *[("role", bad, "unknown", "unknown") for bad in (
        None, "", " ", "UNKNOWN", "None", "identity_unresolved", "IDENTITY_UNRESOLVED", ["architect"], 7)],
    ("provider", Provider.CLAUDE, "claude", "claude"),
    ("provider", "litellm:deepseek", "litellm:deepseek", "litellm:deepseek"),
    *[("provider", bad, "unknown", "unknown") for bad in (None, "", " ", "UNKNOWN", "N/A", ["claude"], 7)],
]
OWN = [
    ("project_id", "proj-a", "proj-a"),
    *[("project_id", bad, "unknown") for bad in (None, "", " ", "UNKNOWN", ["proj-a"], 7)],
    ("dispatch_id", "dlv-1", "dlv-1"),
    *[("dispatch_id", bad, MISSING) for bad in (None, "", " ", "UNKNOWN", ["dlv-1"], 7)],
]


@pytest.mark.parametrize("field,value,from_door,from_start", SHARED)
def test_field_from_the_door_and_from_a_start_line(field, value, from_door, from_start):
    _check(ib.door_block(**{**GIVEN, field: value}), field, from_door)
    start = {**FULL, field: value}
    _check(ib.later_block(project_id="proj-a", dispatch_id="dlv-1", start_line=start), field, from_start)


@pytest.mark.parametrize("field,value,expected", OWN)
def test_the_writers_own_ids(field, value, expected):
    _check(ib.door_block(**{**GIVEN, field: value}), field, expected)
    own = {"project_id": "proj-a", "dispatch_id": "dlv-1", field: value}
    for start in (FULL, None, ib.LOOKUP_FAILED):
        _check(ib.later_block(start_line=start, **own), field, expected)


@pytest.mark.parametrize("field", ["track_id", "parent_dispatch", "role", "provider", "model"])
def test_a_field_the_start_line_lacks(field):
    expected = NOT_RECORDED if field == "track_id" else "unknown"
    start = {key: value for key, value in FULL.items() if key != field}
    _check(ib.later_block(project_id="proj-a", dispatch_id="dlv-1", start_line=start), field, expected)


MODELS = [
    ("opus-5", "opus-5", "opus-5", False),
    ("claude-opus-5", "opus-5", "claude-opus-5", False),
    ("haiku-4-5", "haiku", "haiku-4-5", False),
    ("anthropic/claude-opus-5", "opus-5", "anthropic/claude-opus-5", False),
    (" Claude-Opus-5 ", "opus-5", " Claude-Opus-5 ", False),
    ("claude-sonnet-4-6", "sonnet-4-6", "claude-sonnet-4-6", True),
    ("openrouter/z-ai/glm-5.1", "openrouter/z-ai/glm-5.1", "openrouter/z-ai/glm-5.1", True),
    ("default", "default", "default", True),
    *[(bad, "unknown", "unknown", False) for bad in (
        None, "", "  ", "UNKNOWN", "None", "N/A", "-", ["opus-5"], {"model": "opus-5"}, 7, True, b"opus-5")],
]


@pytest.mark.parametrize("value,model,raw,flag", MODELS)
def test_model_fields(value, model, raw, flag):
    expected = {"model": model, "model_raw": raw, **({"model_unresolved": True} if flag else {})}
    assert ib.model_fields(value) == expected
    assert ib.model_fields(expected["model"], expected["model_raw"]) == expected
    _check(ib.door_block(**{**GIVEN, "model": value}), "model", model)


@pytest.mark.parametrize("earlier,raw", [
    ("claude-opus-5", "claude-opus-5"), (None, "opus-5"), (" ", "opus-5"), ("UNKNOWN", "opus-5"), (["x"], "opus-5")])
def test_an_earlier_raw_name_wins_only_when_it_is_a_name(earlier, raw):
    assert ib.model_fields("opus-5", earlier) == {"model": "opus-5", "model_raw": raw}


def test_an_alias_target_that_is_no_registry_key_gets_the_flag(monkeypatch):
    monkeypatch.setitem(model_normalizer._EXPLICIT_ALIASES, "old-name", "gone-1")
    assert "gone-1" in model_normalizer.canonical_model_names()
    assert ib.model_fields("old-name") == {"model": "gone-1", "model_raw": "old-name", "model_unresolved": True}


@pytest.mark.parametrize("error", [OSError, ValueError])
def test_an_unreadable_registry_keeps_the_name_and_flags_it(monkeypatch, error):
    monkeypatch.setattr(provider_registry, "load", Mock(side_effect=error("registry unreadable")))
    expected = {"model": "claude-opus-5", "model_raw": "claude-opus-5", "model_unresolved": True}
    assert ib.model_fields("claude-opus-5") == expected
    assert ib.model_fields(None) == {"model": "unknown", "model_raw": "unknown"}
    _check(ib.door_block(**GIVEN), "model", "claude-opus-5")


@pytest.mark.parametrize("start_line,dispatch_id,track", [
    (None, "dlv-1", NOT_RECORDED),
    (ib.LOOKUP_FAILED, "dlv-1", "no-track:lookup-failed"),
    (None, None, "no-track:no-dispatch"),
    (ib.LOOKUP_FAILED, None, "no-track:no-dispatch"),
    (FULL, None, "no-track:no-dispatch"),
    ({**FULL, "project_id": "proj-b"}, "dlv-1", NOT_RECORDED),
    ({**FULL, "project_id": None}, "dlv-1", NOT_RECORDED),
    ({**FULL, "dispatch_id": "dlv-10"}, "dlv-1", NOT_RECORDED),
    ({**FULL, "dispatch_id": None}, "dlv-1", NOT_RECORDED),
    ({}, "dlv-1", NOT_RECORDED),
    ([FULL], "dlv-1", NOT_RECORDED)])
def test_without_a_start_line_of_its_own(start_line, dispatch_id, track):
    case = {"project_id": "proj-a", "dispatch_id": dispatch_id, "start_line": start_line}
    block = ib.later_block(**case)
    own = {"project_id": "proj-a", **({"dispatch_id": dispatch_id} if dispatch_id else {})}
    assert block == {**own, "track_id": track, **EMPTY}
    passed = ib.later_block(**case, provider="kimi", model="k3")
    assert passed == {**block, "provider": "kimi", "model": "kimi-k3", "model_raw": "k3"}
    _check(passed, "track_id", track)


def test_with_a_start_line_everything_is_copied_and_a_passed_value_wins():
    before = dict(FULL)
    own = {"project_id": "proj-a", "dispatch_id": "dlv-1", "start_line": FULL}
    assert ib.later_block(**own) == FULL and FULL == before and ib.later_block(**own) is not FULL
    assert ib.later_block(**own, provider="kimi", model="k3") == {
        **FULL, "provider": "kimi", "model": "kimi-k3", "model_raw": "k3"}
    # A report that names no model must not be given the planned one.
    assert ib.later_block(**own, provider=None, model=None) == {
        **FULL, "provider": "unknown", "model": "unknown", "model_raw": "unknown"}


def test_a_track_id_can_never_look_like_a_no_track_value():
    assert ib.NO_TRACK_REASONS == {"none-given", "not-recorded", "no-dispatch", "lookup-failed"}
    for reason in ib.NO_TRACK_REASONS:
        assert not _ID_RE.fullmatch(ib.NO_TRACK_PREFIX + reason)


@pytest.mark.parametrize("line,expected", [
    ({"track_id": "track-1", "track": "A"}, "track-1"),
    ({"track_id": " track-1\n"}, "track-1"),
    *[({"track_id": f"no-track:{reason}", "track": "A"}, "") for reason in sorted(ib.NO_TRACK_REASONS)],
    *[({"track_id": bad}, "") for bad in (
        None, "", "  ", "no-track:", "no-track:other", "unknown", "a b", "../x", "x" * 129, 7, True, ["track-1"], b"track-1")],
    ({"track": "track-1"}, ""), ({}, ""),
    (None, ""), ("track-1", ""), (["track_id"], ""),
])
def test_horizon_track_reads_track_id_only(line, expected):
    assert ib.horizon_track(line) == expected


@pytest.mark.parametrize("odd", [None, 0, [], {}, b"x", "x" * 200_000], ids=["none", "zero", "list", "dict", "bytes", "long"])
def test_no_odd_value_raises_or_leaks(odd):
    blocks = [ib.door_block(**{name: odd for name in GIVEN}, model_raw=odd), ib.model_fields(odd, odd)]
    blocks += [ib.door_block(**{**GIVEN, name: odd}) for name in GIVEN]
    own = {"project_id": "proj-a", "dispatch_id": "dlv-1", "start_line": FULL}
    later = {**own, "provider": "claude", "model": "opus-5", "model_raw": "opus-5"}
    blocks += [ib.later_block(**{**later, name: odd}) for name in later]
    blocks += [ib.later_block(**{name: odd for name in later})]
    blocks += [ib.later_block(**{**own, "start_line": {**FULL, name: odd}}) for name in FULL]
    for block in blocks:
        assert all(type(value) is str or value is True for value in block.values())
        json.dumps(block)
