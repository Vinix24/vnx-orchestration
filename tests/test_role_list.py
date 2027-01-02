"""``vnx guard role``: the real command and the real hook, with a home of their own."""
import fcntl
import json
import os
import subprocess
import sys

from test_role_compaction import desk  # noqa: F401
from test_t0_context_guard import _size
from test_vnx_hook_shim import REPO_ROOT, _vnx_project, world  # noqa: F401

PIP = [sys.executable, "-c", "import sys, vnx_cli.main as m; sys.argv[0] = 'vnx'; sys.exit(m.main())", "guard"]


def _start(desk, *words, entry=(sys.executable, REPO_ROOT / "scripts" / "vnx_guard.py")):  # noqa: F811
    env, pipe = {**os.environ, "HOME": str(desk.world["home"]), "PYTHONPATH": str(REPO_ROOT)}, subprocess.PIPE
    return subprocess.Popen([*entry, "role", *map(str, words)], env=env, cwd=desk.world["tmp"], text=True, stdout=pipe, stderr=pipe)


def _run(desk, *words, **how):  # noqa: F811
    proc = _start(desk, *words, **how)
    return (*proc.communicate(timeout=120), proc.returncode)  # stdout, stderr, exit code


def test_a_refusal_is_one_line_and_changes_nothing(desk):  # noqa: F811
    (tree := desk.folder / ".vnx-data/worktrees/x").mkdir(parents=True)
    before, project, brief = desk.roles.read_bytes(), _vnx_project(desk.world["tmp"] / "p"), ("--brief", "b.md")
    for reason, *words in (("malformed", "Bad", desk.sub, *brief), ("folder_not_physical", "a", "", *brief), ("folder_missing", "a", "gone", *brief),
                           ("brief_outside", "a", desk.sub, "--brief", "../brief.md"), ("brief_not_a_file", "a", desk.folder, "--brief", "sub"),
                           ("already listed, on line 3", "desk/one", desk.sub, *brief), ("already listed", "a", desk.folder, *brief),
                           ("with a T0", "a", project, *brief), ("worktree", "a", tree, *brief), ("--brief", "a", desk.sub)):
        out, err, code = _run(desk, "add", *words)
        assert (out, code, err.count("\n")) == ("", 1, 1) and reason in err, (reason, err)
    assert _run(desk, "remove", "a")[1:] == ("vnx guard role: this name is not listed\n", 1)
    (ledger := desk.state / "receipts.ndjson").mkdir()
    assert _run(desk, "remove", "desk/one")[2] == 1 and not ledger.rmdir()
    with open(desk.state / ".lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert "TimeoutError" in _run(desk, "remove", "desk/one")[1]
    assert desk.roles.read_bytes() == before and not ledger.exists()


def test_other_lines_stay_and_the_hook_answers_in_the_added_folder(desk):  # noqa: F811
    desk.roles.write_bytes(before := b"# mine\r\n\n\xff\t/x\ngone\t/gone/x\tb.md\nlast\t/y")
    (link := desk.world["tmp"] / "link").symlink_to(desk.sub)
    for brief in ("handoff.md", "daily-log/handoff.md"):  # the second one wins when both are there
        (desk.sub / brief).parent.mkdir(exist_ok=True), (desk.sub / brief).write_text("x")
        out, _, code = _run(desk, "add", "new", link)
        assert code == 0 and str(link) in out and "a change from a shell does not" in out and "One Read" not in out
        assert desk.roles.read_bytes() == before + f"\nnew\t{desk.sub}\t{brief}\n".encode() and desk.roles.stat().st_mode & 0o777 == 0o600
        assert f" {desk.sub / brief} " in desk.ask("PreCompact", [_size(1, 200_000)], desk.sub)[0]
        assert _run(desk, "remove", "new")[2] == 0 and desk.roles.read_bytes() == before + b"\n"
    assert _run(desk, "remove", "gone")[2] == 0 and desk.roles.read_bytes() == before.replace(b"gone\t/gone/x\tb.md\n", b"") + b"\n"
    assert [(desk.state / "receipts.ndjson").read_text().count(f'"event": "{event}"') for event in ("role_added", "role_removed")] == [2, 3]


def test_two_adds_at_once_land_and_list_shows_them(desk):  # noqa: F811
    (desk.sub / "big").write_text("\u00e9" * 75_001), (desk.sub / "x").mkdir(), desk.roles.unlink()
    assert "no list" in (shown := _run(desk, "list"))[0] and shown[2] == 0
    both = [_start(desk, "add", "a", desk.sub, "--brief", "big"), _start(desk, "add", "b", desk.sub / "x", "--brief", "new")]
    big, new = [proc.communicate(timeout=120)[0] for proc in both]
    assert "characters: 75001," in big and "first held compaction asks" in new
    out, _, code = _run(desk, "list")
    a, b = sorted(line.split("\t") for line in out.splitlines())
    assert code == 0 and a[:4] + a[5:] == ["a", str(desk.sub), "big", "75001", "ok"] and b == ["b", str(desk.sub / "x"), "new", "missing", "-", "ok"]
    desk.list("no tabs", f"c\t{desk.sub}/gone\tb.md")
    assert _run(desk, "list") == (f"line 3\t-\t-\t-\t-\tmalformed\nc\t{desk.sub}/gone\tb.md\t-\t-\tfolder_missing\n", "", 1)


def test_a_list_that_is_no_regular_file_is_left_alone(desk):  # noqa: F811
    desk.roles.rename(real := desk.roles.with_name("real"))
    for make in (lambda path: path.symlink_to(real), lambda path: (path.unlink(), os.mkfifo(path)), lambda path: (path.unlink(), path.mkdir())):
        make(desk.roles)
        kind = os.lstat(desk.roles)
        for words in (("add", "a", desk.sub, "--brief", "b.md"), ("remove", "desk/one"), ("list",)):
            out, err, code = _run(desk, *words)
            assert (out, code) == ("", 1) and "not a regular file" in err and os.lstat(desk.roles) == kind and real.read_text().startswith("# roles\n\ndesk/one\t")


def test_both_entrances_give_the_same_answer(desk):  # noqa: F811
    add, remove = ("add", "a", desk.sub, "--brief", "b.md"), ("remove", "a")
    said = [[_run(desk, *words, entry=entry) for words in (add, add, ("list",), remove, remove, ("add", "--help"), ())]
            for entry in (["bash", str(REPO_ROOT / "bin" / "vnx"), "guard"], PIP)]
    assert said[0] == said[1] and [code for _, _, code in said[0]] == [0, 1, 0, 0, 1, 0, 2]


def test_a_hand_written_slash_at_the_end_counts_as_the_same_folder(desk):  # noqa: F811
    desk.roles.write_bytes(before := f"mine\t{desk.sub}/\tb.md\n".encode())
    out, err, code = _run(desk, "add", "other", desk.sub, "--brief", "b.md")
    assert (out, code) == ("", 1) and "already listed, on line 1" in err
    assert desk.roles.read_bytes() == before


def test_a_ledger_that_cannot_be_written_leaves_the_list_as_it_is(desk):  # noqa: F811
    desk.state.mkdir(parents=True, exist_ok=True)
    (ledger := desk.state / "receipts.ndjson").write_bytes(b"")
    ledger.chmod(0o400)  # it can still be read, so only the write of the line fails
    before = desk.roles.read_bytes()
    for words in (("add", "a", desk.sub, "--brief", "b.md"), ("remove", "desk/one")):
        out, err, code = _run(desk, *words)
        assert (out, code, err.count("\n")) == ("", 1, 1) and "PermissionError" in err, (words, err)
        assert desk.roles.read_bytes() == before


def test_a_ledger_line_without_an_end_does_not_take_the_next_one_with_it(desk):  # noqa: F811
    desk.state.mkdir(parents=True, exist_ok=True)
    (ledger := desk.state / "receipts.ndjson").write_bytes(torn := b'{"time": "half')
    assert _run(desk, "add", "a", desk.sub, "--brief", "b.md")[2] == 0
    first, last, end = ledger.read_bytes().split(b"\n")
    assert (first, end) == (torn, b"") and json.loads(last)["event"] == "role_added"
