"""The contract test of a session adapter (ADR-121 decision 10); the test of every adapter calls ``check_adapter``."""
from __future__ import annotations

from pathlib import Path
from types import ModuleType
from typing import Callable

from agent_turns import NotRead, resolve_ref


def _check_refs(turns, when: str) -> None:
    for turn in turns:
        for ref in filter(None, (turn.question_ref, turn.answer_ref)):
            assert resolve_ref(ref) == "present", f"a reference must resolve to present ({when})"
        assert turn.state != "answered" or turn.answer_ref, f"an answered turn needs its answer ({when})"


def _grow(adapter, session, data: bytes, steps, whole: dict) -> None:
    """Let the file grow in ``steps`` and read on each time from the position the adapter gave."""
    position, folded = None, {}
    for size in steps:
        session.file.write_bytes(data[:size])
        when, complete = f"file cut at byte {size} of {len(data)}", data.rfind(b"\n", 0, size) + 1
        batch = adapter.read_turns(session, position)
        position = batch.position
        assert position.offset <= complete, f"a position must not pass a half line ({when})"
        _check_refs(batch.turns, when)
        for turn in batch.turns:
            assert turn.state != "answered" or turn == whole.get(turn.key), \
                f"a turn must not be answered before its end is in the file ({when})"
        folded.update((turn.key, turn) for turn in batch.turns)
    assert folded == whole, f"a file that grew must give the turns of one read (steps {steps[:3]})"


def check_adapter(adapter: ModuleType, write_session: Callable[[Path], Path], tmp_path: Path) -> None:
    """Raise ``AssertionError`` with the rule that broke.

    The caller has pointed ``adapter`` at ``tmp_path``. ``write_session(tmp_path)`` writes invented sessions in which
    every turn is finished and returns the file of the main one: two typed questions with noise around them and one
    automatic prompt. A gate run is a second session. At least one typed answer has two or more lines of text: only
    then can the growth show an adapter that takes a half answer for a whole one. An adapter that takes the last line
    of the answer for the end of the turn gives the same record a line too early; its own test must cover that."""
    main_file = Path(write_session(tmp_path)).resolve()
    sessions = list(adapter.discover())
    mains = [s for s in sessions if Path(s.file).resolve() == main_file]
    assert len(mains) == 1, "discover must give the main session exactly once"
    main, turns, whole = mains[0], [], {}
    for session in sessions:
        batch = adapter.read_turns(session, None)
        assert adapter.read_turns(session, batch.position).turns == (), "a second read must give no turn"
        turns += batch.turns
        if session is main:
            whole, last = {turn.key: turn for turn in batch.turns}, batch.position
    typed = [turn for turn in turns if turn.origin == "typed"]
    assert len(typed) == 2, f"exactly two turns must be typed, not {len(typed)}"
    assert all(turn.key in whole and turn.state == "answered" for turn in typed), \
        "both typed turns must be in the main session and answered"
    for origin in ("automatic", "worker"):
        assert any(turn.origin == origin for turn in turns), f"at least one turn must be {origin}"
    _check_refs(turns, "whole file")

    data, cuts = main_file.read_bytes(), [0]
    for line in data.splitlines(keepends=True):  # cut each line in the middle, before its newline and after it
        cuts += [cuts[-1] + len(line) // 2, cuts[-1] + len(line) - 1, cuts[-1] + len(line)]
    for cut in cuts:
        _grow(adapter, main, data, [cut, len(data)], whole)
    _grow(adapter, main, data, cuts, whole)

    main_file.unlink()
    for position in (None, last):
        try:
            adapter.read_turns(main, position)
        except NotRead:
            continue
        raise AssertionError("a session file that is gone must raise NotRead")
