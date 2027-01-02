"""A listed folder without a T0 compacts on a fresh brief: the real shim and guard, with a home of their own."""
import fcntl
import json
import os

import pytest
from test_t0_context_guard import MEASURED_CLAUDE_P_ENV, _read_of, _size, _wrote
from test_vnx_hook_shim import (MEASURED_T0_ENV, PROBE, SHELLS, _ran, _real_world, _released_shim, _shim,  # noqa: F401
                                _vnx_project, _write_probe, hook_coverage, world)

GUARD = hook_coverage.GUARD_ENTRY


class Desk:
    def __init__(self, world, shell):  # noqa: F811
        self.world, self.shell, self.folder = world, shell, world["tmp"].resolve() / "desk"
        self.sub, self.brief, vnx = self.folder / "sub", self.folder / "brief.md", world["home"] / ".vnx"
        self.roles, self.state = vnx / "compaction-roles.tsv", vnx / "role-compaction"
        self.sub.mkdir(parents=True), vnx.mkdir()
        self.brief.write_text("SECRET-IN-BRIEF\n", encoding="utf-8")
        self.list(f"desk/one\t{self.folder}\tbrief.md")

    def list(self, *lines):
        self.roles.write_text("# roles\n\n" + "\n".join(lines), encoding="utf-8")

    def shim(self, cwd, entry=GUARD, **env):
        return _shim(self.world, self.shell, "--scope", "user", entry, cwd=cwd, shim=_released_shim(self.world), **env)

    def ask(self, event, lines, cwd=None, trigger="auto", active=False, **env):
        """(text of the answer, stderr) of the real guard. The text of a block starts with BLOCK."""
        _real_world(self.world)
        cwd, transcript = cwd or self.folder, self.world["tmp"] / "t.jsonl"
        transcript.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
        payload = {"hook_event_name": event, "trigger": trigger, "session_id": "sess-1", "cwd": str(cwd),
                   "prompt": "SECRET-IN-PROMPT", "stop_hook_active": active, "transcript_path": str(transcript)}
        proc = self.shim(cwd, stdin=json.dumps(payload), **{**MEASURED_T0_ENV, **env})
        assert proc.returncode == 0
        out = json.loads(proc.stdout) if proc.stdout.startswith("{") else {"hookSpecificOutput": {"additionalContext": proc.stdout}}
        return "BLOCK " + out["reason"] if "decision" in out else out["hookSpecificOutput"]["additionalContext"], proc.stderr

    def marks(self):
        return len([path for path in self.state.glob("*") if len(path.name) == 64])


@pytest.fixture(params=SHELLS)
def desk(world, request):  # noqa: F811
    return Desk(world, request.param)


def test_the_shim_starts_the_released_guard_in_a_listed_folder_only(desk):
    _write_probe(_vnx_project(desk.folder, "vnx-dev", t0=False) / "scripts" / "hooks", GUARD)
    away, link, tree = desk.folder.with_name("desk-2"), desk.folder.with_name("link"), desk.folder / ".vnx-data/worktrees/x"
    away.mkdir(), tree.mkdir(parents=True), link.symlink_to(desk.folder)
    for cwd, env in ((desk.folder, {"id": "vnx-dev"}), (desk.sub, {}), (away, {"CLAUDE_PROJECT_DIR": link / "sub"})):
        assert _ran(desk.shim(cwd, **env))["ran"] == os.path.realpath(desk.world["hooks"] / GUARD)
    silent = [desk.shim(away, CLAUDE_PROJECT_DIR=away), desk.shim(desk.folder, PROBE), desk.shim(tree),
              desk.shim(desk.folder, CLAUDE_PROJECT_DIR=tree)]
    for make in (os.unlink, os.mkdir, lambda path: (os.rmdir(path), os.mkfifo(path))):  # an opened pipe holds the run
        make(desk.roles)
        silent.append(desk.shim(desk.folder))
    assert {(run.returncode, run.stdout, run.stderr) for run in silent} == {(0, "", "")}


def test_a_t0_goes_before_the_list_and_the_deepest_folder_wins(desk):
    desk.list(f"top\t{desk.folder}\tbrief.md", f"deep\t{desk.sub}\tdeep.md")
    env = {"VNX_T0_ROTATION_STATE_DIR": desk.folder / "s", "VNX_T0_ROTATION_RECEIPTS_FILE": desk.folder / "r.ndjson"}
    text, _ = desk.ask("PreCompact", [_size(1, 450_000)], _vnx_project(desk.folder / "project"), **env)
    assert text.startswith("BLOCK [VNX T0 context-guard]") and not desk.state.exists()
    assert f" {desk.sub / 'deep.md'} " in desk.ask("PreCompact", [_size(1, 450_000)], desk.sub)[0]


def test_the_road_of_one_session(desk):
    said, grown, boundary = [], _wrote(desk.brief, 200_000), {"type": "system", "subtype": "compact_boundary"}
    def ask(event, lines, **extra):
        said.append(desk.ask(event, lines, **extra)[0].replace(str(desk.brief), "<brief>"))
        return said[-1]
    assert ask("UserPromptSubmit", grown) == ""  # no mark: nothing about the size
    assert ask("PreCompact", grown) == ask("PreCompact", grown) and said[-1].startswith("BLOCK ") and "at <brief> with" in said[-1]
    assert "at <brief> with Write or Edit" in ask("UserPromptSubmit", grown) and "was compacted" not in said[-1]
    fresh = _wrote(desk.brief, 110_000, "Edit")
    assert ask("UserPromptSubmit", fresh) == "" and "read <brief> completely" in ask("PreCompact", fresh) and desk.marks() == 0
    lines = [json.loads(line) for line in (desk.state / "receipts.ndjson").read_text().splitlines()]
    assert all(line.pop("time") and line.pop("name") == "desk/one" and line.pop("ceiling") == 600_000 for line in lines)
    assert lines == [{"event": "compaction_held", "reason": "hold", "code": "grown", "tokens": 200_000, "growth": 100_000},
                     {"event": "compaction_allowed", "reason": "fresh", "code": None, "tokens": 110_000, "growth": 10_000}]
    assert "was compacted" in ask("UserPromptSubmit", [*fresh, boundary])
    assert ask("UserPromptSubmit", [*fresh, boundary, *_read_of(desk.brief)]) == ""
    again = [*fresh, boundary, _size(30, 300_000)]
    assert ask("PreCompact", again).startswith("BLOCK ") and desk.marks() == 1
    assert "older than the previous" in ask("UserPromptSubmit", again) and "was compacted" in said[-1]
    assert "Keep the work rules" in ask("PreCompact", again, trigger="manual") and desk.marks() == 0
    kept = "".join(path.name + path.read_text() for path in desk.state.iterdir())
    assert desk.state.stat().st_mode & 0o777 == 0o700 and not [w for w in ("SECRET", "sess-1", str(desk.folder)) if w in kept]
    assert not [word for word in ("T0", "dispatch", "/goal", "SECRET") if word in "".join(said)]


def test_a_faulty_line_does_not_count_and_the_others_do(desk):
    (sub := desk.sub).joinpath("out.md").symlink_to(desk.brief)
    for code, *lines in (("malformed", f"Bad\t{sub}\tb.md"), ("malformed", f"two\t{sub}"), ("folder_not_physical", "a\tsub\tb.md"),
                         ("folder_missing", f"a\t{sub}/gone\tb.md"), ("brief_outside", f"a\t{sub}\t../brief.md"),
                         ("brief_outside", f"a\t{sub}\t{sub}/b.md"), ("brief_outside", f"a\t{sub}\tout.md"),
                         ("folder_twice", f"a\t{sub}\tb.md", f"b\t{sub}\tc.md")):
        desk.list(f"good\t{desk.folder}\tbrief.md", *lines)
        text, err = desk.ask("PreCompact", [_size(1, 200_000)], sub)
        assert f" {desk.brief} " in text and err.splitlines() == [f"role_compaction: line {at} of the list does not count: {code}" for at in (4, 5)[:len(lines)]]
    desk.list(f"good\t{desk.folder}/\tbrief.md", f"bad\t{desk.folder}\t../out.md")  # the slash goes off, and a broken line spoils no good one
    text, err = desk.ask("PreCompact", [_size(1, 200_000)])
    assert f" {desk.brief} " in text and err == "role_compaction: line 4 of the list does not count: brief_outside\n"


def test_a_held_compaction_asks_at_stop_once_per_mark(desk):
    grown, fresh, ledger = _wrote(desk.brief, 200_000), _wrote(desk.brief, 110_000, "Edit"), desk.state / "receipts.ndjson"
    assert desk.ask("Stop", grown) == ("", "")
    for _ in range(2):  # the second time after a compaction that was let through
        assert desk.ask("PreCompact", grown)[0].startswith("BLOCK ")
        for lines, active in ((grown, True), (fresh, False), (_wrote(desk.brief, 650_000), False)):  # the last one is past the ceiling
            assert desk.ask("Stop", lines, active=active) == ("", "")
        ledger.rename(aside := desk.state / "aside"), ledger.mkdir()  # no line, so no changed mark and no block
        assert desk.ask("Stop", grown) == ("", "role_compaction: compaction not recorded: OSError\n")
        ledger.rmdir(), aside.rename(ledger)
        assert desk.ask("Stop", grown) == ("BLOCK " + desk.ask("UserPromptSubmit", grown)[0], "")
        assert desk.ask("PreCompact", grown)[0].startswith("BLOCK ") and desk.ask("Stop", grown) == ("", "")
        assert desk.ask("PreCompact", fresh)[0] and desk.marks() == 0
    assert ledger.read_text().count("brief_asked") == 2


def test_a_tool_call_and_a_session_without_a_person_see_nothing(desk):
    desk.list(f"good\t{desk.folder}\tbrief.md", "faulty")
    for env in (MEASURED_CLAUDE_P_ENV, {"VNX_CURRENT_DISPATCH_ID": "x"}, {"VNX_WORKER_SCOPED": "1"}):
        assert desk.ask("PreCompact", [_size(1, 200_000)], **env) == ("", "")
    assert desk.ask("PreToolUse", [_size(1, 200_000)]) == ("", "") and desk.ask("PreCompact", [_size(1, 200_000)])[1]


def test_a_ledger_that_cannot_be_written_changes_no_answer(desk):
    grown, ledger = _wrote(desk.brief, 200_000), desk.state / "receipts.ndjson"
    ledger.mkdir(parents=True)
    text, err = desk.ask("PreCompact", grown)
    assert text.startswith("BLOCK ") and len(err.splitlines()) == 1 and "not recorded" in err and desk.marks() == 0
    ledger.rmdir()
    ledger.write_text('{"torn', encoding="utf-8")
    assert desk.ask("PreCompact", grown) == (text, "") and desk.marks() == 1
    assert [line[:6] for line in ledger.read_text().splitlines()] == ['{"torn', '{"time']
    with open(desk.state / ".lock", "w") as held:  # by another writer, for longer than the hook has
        fcntl.flock(held, fcntl.LOCK_EX)
        text, err = desk.ask("PreCompact", _wrote(desk.brief, 110_000))
    assert "completely" in text and "TimeoutError" in err and desk.marks() == 0
