"""What an item of a standing grant may be (ADR-116, decisions 2 and 8). Every folder and root is invented."""
import json
import os
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "lib"))

import content_class
import standing_grant_scope as sgs
from content_boundary_pin import pin_boundary

MEASURE, PLAN, GONE = "read_only_measurement", "next_plan_task", object()  # GONE: the field is not there


def item(*argv, **changes):
    return {k: v for k, v in {"id": "m-1", "argv": list(argv), "times": 1, "timeout_s": 30, **changes}.items() if v is not GONE}


@pytest.mark.parametrize("argv, code", [
    (["ls", "-l", "--", "docs"], None), (["stat", "docs/a.md"], None), (["wc", "-l", "docs/a.md"], None),
    (["du", "-sk", "--", "docs"], None), (["df", "-k"], None), (["grep", "-c", "--", "word", "docs/a.md"], None),
    *(([name, "--", "x", "docs"], "program_not_allowed") for name in (
        "git", "find", "sort", "sed", "env", "vnx", "python3", "/bin/ls", "./ls", "", "LS", "ls ")),
    *((line.split(), "input_invalid") for line in (
        "ls", "ls docs", "ls --", "grep -r docs", "grep -r -- docs", "grep -r -f patterns.txt", "du -I docs", "du -I -- -h",
        "du -- docs -h", "grep -- word -", "wc --files0-from=x", "wc --files0-from x", "du --files0-from=x -- docs")),
    *((f"{line} -- x docs".split(), "input_invalid") for line in ("wc --f=x", "wc --files0=x", "du --f x", "du --files0-fro=x",
        *(f"{name} {option}" for name in sgs.READ_ONLY_PROGRAMS for option in ("--li", "--libxo=encoder=x")))),
    *((line.split(), None) for line in ("grep --file=words -- docs/a.md docs", "grep --line-number -- word docs/a.md",
                                        "ls --file-type -- docs", "ls --literal -- docs")),
])
def test_the_command_line_of_a_measurement(argv, code):
    assert sgs.items_refusal(MEASURE, [item(*argv)]) == code


@pytest.mark.parametrize("field, bad", [
    ("id", [GONE, None, 7, True, "", "-x", "--refire", "a b", "a\n", "../a", ["a"]]),
    ("argv", [GONE, None, "wc docs", [], {}, ("wc",), ["wc", None], ["wc", 1], [["wc"]], ["wc", "a\0b"]]),
    ("times", [GONE, None, "1", True, 1.0, 0, -1, float("nan")]),
    ("timeout_s", [GONE, None, "30", True, 30.0, 0, 601, float("inf")]), ("shell", [None, True]),  # no item has a shell
])
def test_a_bad_field_is_input_invalid(field, bad):
    for value in bad:
        assert sgs.items_refusal(MEASURE, [item("df", **{field: value})]) == "input_invalid", value
        assert field != "id" or sgs.items_refusal(PLAN, [{} if value is GONE else {"id": value}]) == "input_invalid", value


def test_the_table_the_limits_the_list_and_the_action():
    assert sgs.READ_ONLY_PROGRAMS == {**dict.fromkeys(("ls", "stat", "wc", "du", "df"), {0}), "grep": {0, 1}}
    assert sgs.items_refusal(MEASURE, [item("df", timeout_s=600, times=99), item("df", id="m-2", timeout_s=1)]) is None
    assert sgs.items_refusal(PLAN, [{"id": "dlv-0a1b"}, {"id": "dlv-0a1c"}]) is None
    for action, items in ((PLAN, [{"id": "a"}, {"id": "a"}]), (MEASURE, [item("df"), item("df")]), (PLAN, [item("df")]),
                          (MEASURE, [{"id": "a"}]), (PLAN, []), (PLAN, None), (PLAN, {"id": "a"}), (PLAN, ["id"]),
                          (PLAN, [None]), (None, [{"id": "a"}]), ("merge", [{"id": "a"}]), ([], [{"id": "a"}])):
        assert sgs.items_refusal(action, items) == "input_invalid", (action, items)


def test_a_plan_task_is_never_a_word_that_the_door_takes_for_another_branch():
    text = (Path(__file__).resolve().parents[1] / "scripts/commands/dispatch.sh").read_text()
    body = text.split("\ncmd_dispatch() {", 1)[1].split("\n}", 1)[0]
    assert set(re.findall(r'\$\{?1(?::-)?\}?"?\s*={1,2}\s*"?([\w-]+)', body)) == sgs.DOOR_WORDS
    assert not re.search(r'\bcase\s+"?\$\{?1\b', body)  # a word in this form would not be read by the line above
    for word in sgs.DOOR_WORDS:
        assert sgs.items_refusal(PLAN, [{"id": "dlv-1"}, {"id": word}]) == "input_invalid"
        assert sgs.items_refusal(PLAN, [{"id": word + "-1"}]) is None and sgs.items_refusal(MEASURE, [item("df", id=word)]) is None


@pytest.fixture
def world(tmp_path, monkeypatch):
    base = tmp_path.resolve()
    for name in ("home/.vnx", "project/docs/sub/in", "Klanten/zeta/in", "Prive/log", "free/deep/x"):
        (base / name).mkdir(parents=True)
    (base / "project/docs/a.md").write_text("word\n")
    monkeypatch.setenv("HOME", str(base / "home"))
    pin_boundary(monkeypatch, base / "boundary.json")
    bound(base)
    return base


def bound(base, text=None, **changes):
    data = {"version": 1, "client_roots": [str(base / "Klanten")], "personal_roots": [str(base / "Prive")], **changes}
    (base / "boundary.json").write_text(json.dumps({k: v for k, v in data.items() if v is not GONE}) if text is None else text)


def refusal(base, *args, scope="docs/a.md", timeout_s=30, own=30):
    return sgs.path_refusal(base / "project", scope, [item("wc", *args, timeout_s=own)], timeout_s=timeout_s)


def test_ordinary_paths_pass_loops_end_and_a_broken_link_is_skipped(world):
    for scope, code in (("docs/a.md", None), ("../Klanten/p.md", "restricted_path")):
        assert sgs.path_refusal(world / "project", scope, [{"id": "dlv-1"}], timeout_s=5) == code
    for name, target in (("up", ".."), ("sub/self", "self"), ("one", "two"), ("two", "one"), ("dead", "nowhere")):
        (world / "project/docs" / name).symlink_to(target)
    assert refusal(world, "-l", "--", "docs", "docs/a.md", "missing.md", "--include=*.md", "", "-") is None


@pytest.mark.parametrize("target", ["Klanten", "Klanten/zeta/in", "Prive/log", "KLANTEN/Zeta", "prive", "Klanten/gone", ""])
def test_a_restricted_root_is_refused_in_every_form(world, target):
    (world / "project/link").symlink_to(path := f"{world}/{target}".rstrip("/"))
    for arg in (path, f"--file={path}", f"-f{path}", f"-rf{path}", f"-f../{target}", f"../{target}", "link", "link/.",
                "--file=link", "-flink", "-rflink", f"x={path}", f"a|{world}/Prive/x"):
        assert refusal(world, arg) == refusal(world, scope=arg) == "restricted_path", arg


@pytest.mark.parametrize("marked, folder", [(True, "sub"), (False, "sub"), (False, "sub/in")])
def test_a_client_below_a_folder(world, marked, folder):
    entry = json.dumps({"projects": [{"path": f"{world}/project/docs/{folder}", "project_id": "zeta-engine"}]})
    (world / ("project/docs/sub/.vnx-project-id" if marked else "home/.vnx/projects.json")).write_text("zeta-engine" if marked else entry)
    assert refusal(world, "docs") is None
    bound(world, client_project_ids=["zeta-engine"])
    assert (refusal(world, "docs"), refusal(world, "docs/a.md")) == ("restricted_path", None)


@pytest.mark.parametrize("target", ["Klanten/zeta", "Prive", ""])
def test_the_walk_follows_a_link_behind_a_link(world, target):
    (world / "project/docs/sub/out").symlink_to(world / "free")
    assert refusal(world, "docs") is None
    (world / "free/deep/last").symlink_to(world / target)
    assert refusal(world, "docs") == refusal(world, "--x=docs") == refusal(world, "-Idocs") == "restricted_path"


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a folder of mode 000")
def test_an_unreadable_folder_is_refused_also_behind_a_link(world):
    (world / "project/docs/out").symlink_to(world / "free/deep/x")
    for shut in (world / "free/deep/x", world / "free/deep"):
        shut.chmod(0)
        found = {refusal(world, "docs"), refusal(world, "../free")}
        shut.chmod(0o755)
        assert found == {"restricted_path"}
    assert refusal(world, "docs", "../free") is None


@pytest.mark.parametrize("limit", [1e-9, 0, -1, None, "30", float("nan")])
def test_a_walk_above_its_time_or_without_a_usable_limit_is_refused(world, limit):
    assert refusal(world, "docs", timeout_s=limit) == refusal(world, "docs", own=1e-9) == "restricted_path"


@pytest.mark.parametrize("text, changes", [
    *((text, {}) for text in ("{", "", "[]")), *((None, {key: value}) for key, value in (
        ("version", 2), ("client_roots", GONE), ("client_roots", None), ("client_roots", ["Klanten"]),
        ("personal_roots", GONE), ("personal_roots", ["Prive"]), ("client_project_ids", "zeta")))])
def test_a_boundary_that_is_not_whole_is_unreadable(world, text, changes):
    bound(world, text, **changes)
    assert refusal(world, "docs") == "boundary_unreadable"
    (world / "boundary.json").unlink()
    assert refusal(world, "docs") == "boundary_unreadable"


def test_any_exception_or_unknown_answer_is_a_refusal_without_a_path(world, monkeypatch, caplog, capfd):
    for bad in (None, [None], [{"id": "a", "argv": "wc docs"}], [{"id": "a", "times": 1}], [item("wc", 7)], "docs"):
        assert sgs.path_refusal(world / "project", "docs/a.md", bad, timeout_s=5) == "restricted_path", bad
    assert refusal(world, scope=None) == refusal(world, scope="") == refusal(world, "a\0b") == "restricted_path"
    for name, answer in (("classify_path", lambda *_a, **_k: 1 / 0), ("classify_text", lambda *_a, **_k: 1 / 0),
                         ("classify_path", lambda *_a, **_k: None),
                         ("classify_path", lambda *_a, **_k: content_class.Origin("new-class"))):
        with monkeypatch.context() as patch:
            patch.setattr(content_class, name, answer)
            assert refusal(world, "docs") == "restricted_path"
    (world / "project/docs/.vnx-project-id").mkdir()
    assert refusal(world, "docs/a.md") == "restricted_path"
    assert not caplog.records and capfd.readouterr() == ("", "")
