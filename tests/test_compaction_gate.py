"""tests/test_compaction_gate.py: may an automatic compaction of a T0 go through (dlv-5ce8d73cfaf0)."""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "lib"))

import compaction_gate as gate

T = 1_800_000_000  # a fixed moment; every time below is a number of seconds after it
OPUS = "claude-opus-5-6"
SECRET = "SECRET-IN-BRIEF"


def _at(seconds: float) -> str:
    return datetime.fromtimestamp(T + seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _request(at, size, *blocks, model=OPUS, sidechain=False):
    return {"type": "assistant", "isSidechain": sidechain, "timestamp": _at(at), "message": {
        "model": model, "content": list(blocks), "usage": {"input_tokens": 1, "cache_read_input_tokens": size - 1}}}


def _call(name, call_id="c1", **args):
    return {"type": "tool_use", "id": call_id, "name": name, "input": args}


def _result(at, call_id="c1", sidechain=False, **extra):
    return {"type": "user", "isSidechain": sidechain, "timestamp": _at(at), "message": {
        "content": [{"type": "tool_result", "tool_use_id": call_id, "content": SECRET, **extra}]}}


def _boundary(at, post=20_000, sidechain=False):
    return {"type": "system", "subtype": "compact_boundary", "isSidechain": sidechain, "timestamp": _at(at),
            "compactMetadata": {"trigger": "auto", "postTokens": post}}


@pytest.fixture
def brief(tmp_path):
    path = tmp_path / "project" / "daily-log" / "handoff.md"
    path.parent.mkdir(parents=True)
    path.write_text(SECRET, encoding="utf-8")
    _touch(path, 11)
    return path


def _touch(path, seconds):
    os.utime(path, ns=(0, T * 10**9 + int(seconds * 1000) * 10**6))


def _gate(path, brief, trigger="auto", limit=600_000):
    return gate.decide(path, brief, trigger, hard_tokens=int(limit))


def _decide(brief, entries, trailer="", trigger="auto", hard=600_000, at=None):
    transcript = (brief or at).parent / "t.jsonl"
    transcript.write_text("".join(json.dumps(e) + "\n" for e in entries) + trailer, encoding="utf-8")
    return _gate(transcript, brief, trigger, hard)


def _written(brief, now=110_000, **result):
    """The brief was written by a call at second 10 whose result came at 12; the context is ``now``."""
    return [_request(10, 100_000, _call("Write", file_path=str(brief))), _result(12, **result), _request(20, now)]


def _held(decision, code):
    return (decision.allow, decision.reason, decision.code) == (False, "hold", code)


def test_a_compaction_that_is_not_automatic_goes_through(brief):
    assert {_decide(brief, [], trigger=t) for t in ("manual", None, "", "AUTO")} == {gate.Decision(True, "typed")}


def test_a_fresh_brief_goes_through_with_its_numbers(brief):
    for trailer in ("", '{"type": "assistant", "usage"'):  # a broken last line is skipped
        assert _decide(brief, _written(brief), trailer) == gate.Decision(True, "fresh", None, 110_000, 10_000, 600_000)


def test_a_transcript_that_cannot_be_read_or_has_no_size(brief, tmp_path):
    for path in (None, "", tmp_path / "absent", tmp_path, "nul\0byte"):
        assert _gate(path, brief) == gate.Decision(True, "unreadable", "no_transcript")
    unmeasured = gate.Decision(True, "unreadable", "no_size")
    assert _decide(brief, []) == unmeasured
    assert _decide(brief, [_result(1)], trailer='{"type": "assist') == unmeasured
    assert _decide(brief, [_request(1, 9_000), _boundary(2, post=None)]) == unmeasured
    assert _decide(brief, [], trailer='{"usage": ' + "9" * 5000 + "}") == unmeasured


@pytest.mark.parametrize("model", ["claude-opus-99", "claude-sonnet-6-1", None, 7])
def test_a_model_the_registry_does_not_have(brief, model):
    decision = _decide(brief, [_request(1, 9_000, model=model)])
    assert decision == gate.Decision(True, "unreadable", "unknown_model", 9_000)


@pytest.mark.parametrize("window", [None, 0, -1])
def test_a_registry_without_the_window_is_an_unknown_model(brief, monkeypatch, window):
    from providers import provider_registry as registry
    loaded = registry.load()
    loaded["anthropic"].models["opus-5-6"].context_window = window
    monkeypatch.setattr(registry, "load", lambda *_: loaded)
    assert _decide(brief, _written(brief)).code == "unknown_model"
    monkeypatch.setattr(registry, "load", lambda *_: open(brief.with_name("absent.yaml")))
    assert _decide(brief, _written(brief)).code == "unknown_model"


def test_a_brief_that_cannot_be_looked_at(brief):
    _decide(brief, _written(brief))
    loop = brief.with_name("loop.md")
    loop.symlink_to(loop)  # ELOOP, for root as well
    for path in (loop, Path("nul\0byte")):
        assert _gate(brief.parent / "t.jsonl", path) == gate.Decision(True, "unreadable", "brief_error", 110_000, None, 600_000)


def test_no_brief(brief):
    entries = _written(brief)
    assert _held(_decide(None, entries, at=brief), "brief_missing")
    assert _held(_decide(brief.with_name("absent.md"), entries), "brief_missing")
    assert _held(_decide(brief.parent, entries), "brief_missing")
    brief.write_text("", encoding="utf-8")
    _touch(brief, 11)
    assert _held(_decide(brief, entries), "brief_missing")


@pytest.mark.parametrize("model, tokens, hard, allow", [
    ("claude-opus-4-8", 179_999, 600_000, False), ("claude-opus-4-8", 180_000, 600_000, True),
    (OPUS, 599_999, 600_000, False), (OPUS, 600_000, 600_000, True),
    (OPUS + "[1m]", 899_999, 950_000, False), (OPUS + "[1m]", 900_000, 950_000, True)])
def test_the_ceiling_is_the_smaller_of_hard_and_90_percent_of_the_window(brief, model, tokens, hard, allow):
    decision = _decide(None, [_request(1, tokens, model=model)], hard=hard, at=brief)
    assert decision.ceiling == (180_000 if "4-8" in model else min(hard, 900_000))
    assert (decision.allow, decision.reason, decision.code) == (allow, "ceiling" if allow else "hold", "brief_missing")


@pytest.mark.parametrize("now, allow", [(140_000, True), (140_001, False), (90_000, True)])
def test_growth_up_to_the_limit_is_fresh(brief, now, allow):
    decision = _decide(brief, _written(brief, now))
    assert (decision.allow, decision.code, decision.growth) == (allow, None if allow else "grown", now - 100_000)


def test_growth_counts_from_an_earlier_request_or_is_unproven(brief):
    earlier, entries = _request(5, 100_000), _written(brief)
    del entries[0]["message"]["usage"]
    assert _decide(brief, [earlier] + entries).growth == 10_000
    assert _held(_decide(brief, entries), "grown")
    assert _held(_decide(brief, [earlier, _boundary(6)] + entries), "grown")


@pytest.mark.parametrize("mtime, fresh", [(9, True), (8, False), (13, True), (14, False)])
def test_one_second_of_slack_around_the_write(brief, mtime, fresh):
    _touch(brief, mtime)
    decision = _decide(brief, _written(brief))
    assert decision.allow if fresh else _held(decision, "not_written_here")


def test_a_write_by_another_session(brief):
    read = [_request(10, 100_000, _call("Read", file_path=str(brief))), _result(12)]
    assert _held(_decide(brief, read), "not_written_here")
    _touch(brief, 300)
    assert _held(_decide(brief, _written(brief) + [_request(400, 111_000)]), "not_written_here")


@pytest.mark.parametrize("result", [{"is_error": True}, {"is_error": None}, {"is_error": "no"}, {"call_id": "c2"}])
def test_a_write_without_a_good_result_is_none(brief, result):
    assert _held(_decide(brief, _written(brief, **result)), "not_written_here")


@pytest.mark.parametrize("line", [0, 1])
@pytest.mark.parametrize("stamp", [None, 7, "soon", "2027-01-15T08:00:11"])
def test_a_write_without_a_readable_time_is_none(brief, line, stamp):
    entries = _written(brief)
    entries[line]["timestamp"] = stamp
    assert _held(_decide(brief, entries), "not_written_here")


@pytest.mark.parametrize("name, args, fresh", [
    *[("Bash", {"command": command, "run_in_background": background}, False) for background in (False, True)
      for command in ("cat > daily-log/handoff.md", "cat daily-log/handoff.md", "cat > other.md", None)],
    ("Edit", {"file_path": "{brief}"}, True), ("Edit", {"file_path": "{link}"}, True),
    ("Write", {"file_path": "{other}"}, False), ("Write", {"file_path": "daily-log/handoff.md"}, False),
    ("Write", {"file_path": "nul\0{brief}"}, False), ("Write", {}, False), ("Write", {"file_path": "{brief}"}, True)])
def test_what_counts_as_a_write_of_the_brief(brief, tmp_path, name, args, fresh):
    (tmp_path / "link").symlink_to(brief.parent)
    paths = {"brief": brief, "link": tmp_path / "link" / "handoff.md",
             "other": tmp_path / "elsewhere" / "daily-log" / "handoff.md"}
    args = {k: v.format(**paths) if isinstance(v, str) else v for k, v in args.items()}
    decision = _decide(brief, [_request(10, 100_000, _call(name, **args)), _result(11)])  # the brief's own time
    assert decision.reason == "fresh" if fresh else _held(decision, "not_written_here")


def test_a_bash_after_the_edit_holds_until_the_next_edit(brief):
    entries, args = [], {"file_path": str(brief), "command": "date >> daily-log/handoff.md"}
    for at, name, code in ((10, "Edit", None), (20, "Bash", "not_written_here"), (30, "Edit", None)):
        entries += [_request(at, 100_000, _call(name, f"c{at}", **args)), _result(at + 2, f"c{at}")]
        _touch(brief, at + 1)
        assert _decide(brief, entries).code == code


def test_a_sidechain_never_counts(brief):
    side = [_request(10, 100_000, _call("Write", file_path=str(brief)), sidechain=True), _result(12, sidechain=True)]
    assert _held(_decide(brief, side + [_request(20, 110_000)]), "not_written_here")
    noise = [_boundary(21, sidechain=True), _request(22, 500_000, model="other", sidechain=True)]
    assert _decide(brief, _written(brief) + noise).growth == 10_000


def test_the_write_against_the_newest_boundary(brief):
    after = [_boundary(30), _request(40, 50_000)]
    assert _held(_decide(brief, [_boundary(5)] + _written(brief) + after), "written_before_compaction")
    assert _held(_decide(brief, _written(brief) + after[:1]), "written_before_compaction")
    assert _decide(brief, [_boundary(1), _request(2, 50_000), _boundary(5)] + _written(brief)).reason == "fresh"


def test_no_text_of_brief_or_transcript_comes_out(brief, capfd, caplog):
    entries = _written(brief)
    for lines in (entries, entries[:2], [_request(1, 9, model=SECRET)], [_boundary(1)] + entries):
        assert SECRET not in repr(_decide(brief, lines, trailer=SECRET))
    assert capfd.readouterr() == ("", "") and caplog.text == ""


def test_the_instruction_differs_only_in_its_path():
    one, two = gate.instruction(Path("/a/one.md")), gate.instruction(Path("/b/two.md"))
    assert one.index("read /a/one.md completely") < one.index("work rules")
    assert one.replace("/a/one.md", "/b/two.md") == two


def test_a_long_transcript_with_the_write_at_its_start(brief, capsys):
    filler = [_request(20, 110_000, {"type": "text", "text": "x" * 5_000}), _result(21, call_id="other")] * 10_000
    entries = _written(brief) + filler
    _decide(brief, entries)
    transcript, started = brief.parent / "t.jsonl", time.perf_counter()
    decision = _gate(transcript, brief)
    with capsys.disabled():
        print(f"\n{transcript.stat().st_size} bytes decided in {time.perf_counter() - started:.2f} s")
    assert transcript.stat().st_size >= 50 * 10**6 and decision.reason == "fresh"
