"""compaction_brief: which brief counts, and what counts as having read it after a compaction."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "lib"))

import compaction_brief as cb  # noqa: E402

BOUNDARY = {"type": "system", "subtype": "compact_boundary"}  # also without any metadata


def _call(path, name="Read", result=(), side=False, **args) -> list:
    """A tool call and, unless ``result`` is None, its result with these extra fields."""
    block = {"type": "tool_use", "id": "t1", "name": name, "input": {"file_path": str(path), **args}}
    lines = [{"type": "assistant", "isSidechain": side, "message": {"content": [block]}}]
    if result is not None:
        answer = {"type": "tool_result", "tool_use_id": "t1", **dict(result)}
        lines.append({"type": "user", "isSidechain": side, "message": {"content": [answer]}})
    return lines


@pytest.fixture
def brief(tmp_path) -> Path:
    path = tmp_path / "p" / "daily-log" / "handoff.md"
    path.parent.mkdir(parents=True)
    path.write_text("rules\n", encoding="utf-8")
    return path.resolve()


def _unread(tmp_path, brief, lines) -> bool:
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("".join((x if isinstance(x, str) else json.dumps(x)) + "\n" for x in lines), encoding="utf-8")
    return cb.unread_since_compaction(transcript, brief)


@pytest.mark.parametrize("after", [
    lambda b: [],
    lambda b: _call(b, "Bash", command=f"ls {b}"),
    lambda b: _call(b, "Bash", command=f"cat {b}"),
    lambda b: _call(b, offset=1),
    lambda b: _call(b, limit=2000),
    lambda b: _call(b, result={"is_error": True}),
    lambda b: _call(b, result={"is_error": "unknown"}),
    lambda b: _call(b, result={"tool_use_id": "other"}),
    lambda b: _call(b, result={"tool_use_id": ["t1"]}),
    lambda b: _call(b, result=None),
    lambda b: _call(b, "Write", content="x"),
    lambda b: _call(b, "Edit", old_string="a", new_string="b"),
    lambda b: _call(b, side=True),
    lambda b: _call(b.parents[2] / "other" / "daily-log" / "handoff.md"),
    lambda b: _call("daily-log/handoff.md"),
    lambda b: _call("/\0"),
    lambda b: _call(b) + [BOUNDARY],
    lambda b: ['{"tool_result" "Read" broken', '["Read"]', {"type": "user", "message": {"content": '"Read"'}}],
], ids=["nothing", "ls", "cat", "offset", "limit", "is_error", "unknown is_error", "other id", "malformed id", "no result",
        "Write", "Edit", "sidechain", "other project", "relative", "NUL", "between boundaries", "malformed lines"])
def test_what_is_no_read_after_the_boundary(tmp_path, brief, after):
    assert _unread(tmp_path, brief, [*_call(brief), BOUNDARY, *after(brief)]) is True


def test_a_complete_read_after_the_boundary_counts_also_through_a_symlink(tmp_path, brief):
    (tmp_path / "link").symlink_to(brief.parents[1], target_is_directory=True)
    for path in (brief, tmp_path / "link" / "daily-log" / "handoff.md"):
        assert _unread(tmp_path, brief, [BOUNDARY, *_call(path, result={"is_error": False}), {"type": "user"}]) is False


@pytest.mark.parametrize("file,unread", [
    ({"numLines": 20, "totalLines": 96}, True), ({"numLines": 96, "totalLines": 96}, False), ({}, False),
    (None, False), ("text", False), ({"numLines": 20}, False), ({"numLines": "20", "totalLines": 96}, False),
    ({"numLines": None, "totalLines": 96}, False), ({"numLines": True, "totalLines": 96}, False)])
def test_a_read_that_gave_only_the_first_page_does_not_count(tmp_path, brief, file, unread):
    call, answer = _call(brief)
    assert _unread(tmp_path, brief, [BOUNDARY, call, {**answer, "toolUseResult": {"type": "text", "file": file}}]) is unread
    assert _unread(tmp_path, brief, [BOUNDARY, call, {**answer, "toolUseResult": "text"}]) is False


def test_without_a_boundary_or_a_readable_transcript_nothing_is_asked(tmp_path, brief):
    assert _unread(tmp_path, brief, [{**BOUNDARY, "isSidechain": True}]) is False
    for transcript in ("", tmp_path / "gone.jsonl", tmp_path):
        assert cb.unread_since_compaction(transcript, brief) is False


def test_brief_path(tmp_path, brief):
    root = tmp_path / "p"
    assert cb.brief_path(root) == brief
    (tmp_path / "outside.md").write_text("x")
    for make in (brief.touch, lambda: None, lambda: brief.symlink_to(tmp_path / "outside.md"),
                 lambda: brief.symlink_to(brief), brief.mkdir):  # empty, missing, outside, a loop, a folder
        brief.unlink(missing_ok=True)
        make()
        assert cb.brief_path(root) is None
