"""What the merge door writes after the merge (ADR-109 MR-3b): did the tested pair land, and does the PR change its own test."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / name) for name in ("scripts", "scripts/lib", "tests")]

import pr_merge  # noqa: E402
from test_merge_preflight_merge_result import on  # noqa: E402,F401
from test_merge_result_gate import world  # noqa: E402,F401
from test_pr_merge_door_permit import _merged, _run, door  # noqa: E402,F401

COMMAND, WORD, CONFIG, CHECK = "VNX_MERGE_RESULT_COMMAND", "quokkaword", ".vnx/config.yml", "scripts/ci/pre_push_check.py"


@pytest.fixture
def land(on, world, monkeypatch):
    """Tests the pair with the real runner, merges it in the real repository through the door; the receipt field."""
    seen = {"git": [], "gh": lambda oid: (0, json.dumps({"mergeCommit": {"oid": oid}})), "fail": lambda args: False, "empty": "none"}

    def git(args, timeout=None):
        seen["git"].append(args)
        if seen["fail"](args):
            raise OSError(WORD)
        args = ["version", "--build-options"] if args[-1].endswith(seen["empty"]) else args  # no commit id
        return subprocess.run(["git", "-C", str(world.root), *args], capture_output=True, text=True, timeout=timeout)

    def merge(how, between):
        between()
        for args in {"squash": (("merge", "-q", "--squash", world.head), ("commit", "-qm", "squash")),
                     "merge": (("merge", "-q", "--no-ff", "-m", "merge", world.head),),
                     "rebase": (("cherry-pick", f"{world.base}..{world.head}"),)}[how]:
            world.git(world.root, *args)
        world.git(world.root, "push", "-q", "origin", "main")
        seen["oid"], world.before = world.git(world.root, "rev-parse", "HEAD"), world.snapshot()
        return True, ""

    def run(how="squash", between=lambda: None, command=f"true {WORD}", after=lambda: None):
        monkeypatch.setenv(COMMAND, command)
        assert world.run(command or None).state == "pass"
        after()
        on.merge = lambda: merge(how, between)
        assert _run(f"--{how}") == 0
        return _merged(on).get("merge_result", {})

    monkeypatch.setattr(pr_merge, "_git_in_target", git)
    monkeypatch.setattr(pr_merge, "_gh", lambda args, **k: subprocess.CompletedProcess(args, *seen["gh"](seen["oid"]), ""))
    run.seen = seen
    return run


def pr_with(world, files):
    """One more commit on the PR."""
    for name in files:
        (world.root / name).parent.mkdir(parents=True, exist_ok=True)
    world.first = world.head
    world.head = world.commit(files, pr=True)


@pytest.mark.parametrize("how, parent", [("squash", "tested"), ("merge", "tested"), ("rebase", "not_comparable")])
def test_a_merge_that_lands_as_tested(land, on, world, how, parent):
    pr_with(world, {"d.txt": "2\n"})
    field = land(how)
    assert (field.get("landed"), field.get("parent"), field.get("tree")) == ("as_tested", parent, "tested")
    assert field["result_tree"] == _merged(on)["merged_tree"] and on.items == [] and "blocker" not in field


@pytest.mark.parametrize("how, landed", [("squash", "untested_base"), ("merge", "untested_base"), ("rebase", "other_tree")])
def test_main_that_moved_with_a_file_opens_a_blocker(land, on, world, how, landed):
    field = land(how, between=lambda: world.commit({"c.txt": "new\n"}))
    assert (field.get("landed"), field.get("tree"), field.get("blocker")) == (landed, "other", "OI-1")
    (item,) = on.items
    assert (item["severity"], item["title"]) == ("blocker", "PR #7: main holds a tree that nobody tested")
    assert f"vnx pre-push-check --base {land.seen['oid']}^1" in item["details"]


def test_main_that_moved_with_an_empty_commit_is_no_blocker(land, on, world):
    field = land(between=lambda: world.git(world.root, "commit", "-q", "--allow-empty", "-m", "empty"))
    assert (field.get("landed"), field.get("parent"), field.get("tree")) == ("untested_base", "other", "tested") and on.items == []


@pytest.mark.parametrize("case", ["gh fails", "no commit", "null", "no json", "no budget", "git raises", "parent raises", "no parent id"])
def test_what_cannot_be_read_is_unknown_and_the_door_still_ends_well(land, on, monkeypatch, capsys, case):
    answers = {"gh fails": (1, ""), "no commit": (0, "{}"), "null": (0, '{"mergeCommit": null}'), "no json": (0, "x")}
    if case in answers:
        land.seen["gh"] = lambda oid: answers[case]
    elif case == "no budget":
        monkeypatch.setattr(pr_merge._MergeTreeBudget, "remaining", lambda self: 0.0)
    elif case == "no parent id":
        land.seen["empty"] = "^1"
    else:
        land.seen["fail"] = lambda args: case == "git raises" or args[-1].endswith("^1")
    field = land()
    assert field.get("landed") == "unknown" and field["landed_reason"] and on.items == []
    assert WORD not in json.dumps(field) + "".join(capsys.readouterr())


def test_two_looks_at_one_merge_open_one_blocker_in_the_real_store(land, world, monkeypatch, tmp_path):
    monkeypatch.delitem(sys.modules, "open_items_manager")  # the fake of the door
    import open_items_manager as store
    for name in ("STATE_DIR", "OPEN_ITEMS_FILE", "DIGEST_FILE", "MARKDOWN_FILE", "AUDIT_LOG"):
        monkeypatch.setattr(store, name, tmp_path / "items" / ("" if name == "STATE_DIR" else getattr(store, name).name))
    real = getattr(pr_merge, "_merge_result_after_merge", None)
    monkeypatch.setattr(pr_merge, "_merge_result_after_merge", lambda *a: [real(*a), real(*a)][1], raising=False)
    field = land(between=lambda: world.commit({"c.txt": "new\n"}))
    assert [item["id"] for item in store.load_items()["items"]] == [field.get("blocker")]


def test_a_blocker_that_cannot_be_written_is_named_and_the_exit_code_stays(land, world, monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "open_items_manager", None)
    field = land(between=lambda: world.commit({"c.txt": "new\n"}))
    assert field.get("blocker") == "not_written: ModuleNotFoundError" and "BLOCKER (not_written" in capsys.readouterr().err


@pytest.mark.parametrize("command, config, files, changed", [
    ("", f'"true {WORD}"', {CONFIG: f"pre_push_command: true {WORD} b\n"}, True), (f"true {WORD}", None, {CHECK: "x\n"}, True),
    (f'sh "my dir/gate.sh" {WORD}', None, {"my dir/gate.sh": "true\n"}, True), (f"sh -c 'sh ./gate.sh {WORD}'", None, {"gate.sh": "true\n"}, True),
    (f'sh "$PWD/gate.sh" {WORD}', None, {"gate.sh": "true\n"}, True), ("", f'"sh gate.sh {WORD}"', {"gate.sh": "true\n"}, True),
    ("", f'"true gate.sh {WORD}"', {"d.txt": "2\n"}, False), (f"true nowhere/gate.sh {WORD}", None, {"gate.sh": "true\n"}, False),
    (f"true {WORD} # don't", None, {"d.txt": "2\n"}, None)])
def test_a_pr_that_changes_its_own_test_is_named_without_the_command(land, on, world, capsys, command, config, files, changed):
    if config:  # the PR starts at the commit with the file, so the two sides do not conflict
        world.base = world.head = world.commit({CONFIG: f"pre_push_command: {config}\n"})
    pr_with(world, files)
    field = land(command=command)
    printed = "".join(capsys.readouterr()) + on.ledger.read_text()
    assert field.get("test_command_changed", "absent") is changed and field["landed"] == "as_tested"
    assert ("changes what decides its own test" in printed) == (changed is True) and ("test_command_reason" in field) == (changed is None)
    assert WORD not in printed


@pytest.mark.parametrize("case", ["the diff raises", "another command now", "no setting"])
def test_an_own_test_that_cannot_be_judged_is_null_with_a_reason(land, on, monkeypatch, capsys, case):
    land.seen["fail"] = lambda args: case == "the diff raises" and args[0] == "diff"
    after = {"another command now": lambda: monkeypatch.setenv(COMMAND, f"false {WORD}"),
             "no setting": lambda: monkeypatch.setattr("merge_preflight_merge_result._setting", lambda key, *a: ("off" if "STABILITY" in key else None, "x"), raising=False)}
    field = land(after=after.get(case, lambda: None))
    assert field.get("test_command_changed", "absent") is None and field["test_command_reason"] and field["landed"] == "as_tested"
    assert WORD not in "".join(capsys.readouterr()) + on.ledger.read_text()


def test_mode_off_makes_no_extra_call_and_writes_no_field(land, on, monkeypatch):
    monkeypatch.setenv("VNX_MERGE_RESULT_MODE", "off")
    assert land() == {} and "merge_result" not in _merged(on) and on.items == []
    assert [args[0] for args in land.seen["git"]] == ["cat-file", "rev-parse"] * 2  # the record of DR-7, as before
