"""action_class_guard (ADR-118 decision 2): a lowered action class and a second list of classes are red in CI."""

import ast
import json
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "lib"))

import action_class_guard as guard
import action_classes as ac
import governance_evaluator
import steering_proposal_store

REL = "scripts/lib/action_classes.json"
GATES = {"internal_reversible": "log", "internal_consequence": "rule", "outward": "operator", "code": "dispatch_door"}
OWN, OTHER, NEW = "B-20270101-00000001", "B-20270101-00000002", "B-20270102-00000003"
PLAIN = {"class": "internal_consequence", "open": False, "account_check": True, "data_classes": ["own"],
         "content_schema": "mail/1", "description": "Invented", "decision": None}
ROWS = {"act.one": {**PLAIN, "decision": OWN}, "act.two": {**PLAIN, "decision": OTHER}}


def as_bytes(rows, classes=GATES):
    return json.dumps({"version": 1, "classes": classes, "outside": ["invented"],
                       "actions": [{"action": name, **row} for name, row in rows.items()]}).encode()


def lowered(base, head, classes=GATES):
    return guard.lowered(ac._parse(as_bytes(base)), ac._parse(as_bytes(head, classes)))


def one(**fields):
    return {**ROWS, "act.one": {**ROWS["act.one"], **fields}}


KINDS = {"lower class": {"class": "internal_reversible"}, "newly opened": {"open": True},
         "added data class client": {"data_classes": ["client", "own"]},
         "dropped account check": {"account_check": False}, "another door": {"class": "code"}}


@pytest.mark.parametrize("kind", KINDS)
def test_each_kind_needs_a_new_id_on_its_own_row(kind):
    for decision in (OWN, OTHER, None):
        assert lowered(ROWS, one(**KINDS[kind], decision=decision)) == (f"act.one: {kind}",)
    assert lowered(ROWS, one(**KINDS[kind], decision=NEW)) == ()
    elsewhere = {**one(**KINDS[kind]), "act.two": {**ROWS["act.two"], "decision": NEW}}
    assert lowered(ROWS, elsewhere) == (f"act.one: {kind}",)
    # The way back is stricter, except from another door.
    assert lowered(one(**KINDS[kind]), ROWS) == (("act.one: another door",) if kind == "another door" else ())


TWO = {"open": True, "account_check": False}
SWAPPED = {**GATES, "internal_consequence": "operator", "outward": "rule"}
RENAMED = {**{name: gate for name, gate in GATES.items() if name != "outward"}, "outer": "operator"}


@pytest.mark.parametrize("base, head, classes, expected", [
    (ROWS, ROWS, GATES, ()),
    (ROWS, one(**TWO), GATES, ("act.one: newly opened", "act.one: dropped account check")),
    (ROWS, one(**TWO, decision=NEW), GATES, ()),
    (ROWS, {name: {**row, **TWO, "decision": NEW} for name, row in ROWS.items()}, GATES, ()),  # each row carries it
    (one(**{"class": "outward"}), ROWS, GATES, ("act.one: lower class",)),
    (one(**{"class": "outward"}), one(**{"class": "internal_reversible"}), GATES, ("act.one: lower class",)),
    (one(**{"class": "outward"}), one(**{"class": "code"}), GATES, ("act.one: another door",)),
    (one(**{"class": "code"}), one(**{"class": "outward"}), GATES, ("act.one: another door",)),
    (ROWS, {"act.one": {**ROWS["act.one"], "decision": NEW}}, GATES, ("act.two: removed",)),
    (ROWS, {**ROWS, "act.new": PLAIN}, GATES, ()),
    (ROWS, {**ROWS, "act.new": {**PLAIN, "open": True}}, GATES, ("act.new: newly opened",)),
    (ROWS, {**ROWS, "act.new": {**PLAIN, "open": True, "decision": OWN}}, GATES, ("act.new: newly opened",)),
    (ROWS, {**ROWS, "act.new": {**PLAIN, "open": True, "decision": NEW}}, GATES, ()),
    (ROWS, one(decision=NEW), SWAPPED, ("class internal_consequence: another gate", "class outward: another gate")),
    (ROWS, ROWS, RENAMED, ("class outer: another gate", "class outward: another gate")),
])
def test_the_table_of_changes(base, head, classes, expected):
    assert lowered(base, head, classes) == expected


def git(repo, *args):
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True)
    assert done.returncode == 0, f"git {args} gave {done.returncode}: {done.stderr.decode(errors='replace')}"
    return done.stdout


def lowered_since_the_merge_base(repo):
    """On main itself the merge base is the commit itself, so nothing differs there."""
    base = git(repo, "merge-base", "origin/main", "HEAD").decode().strip()
    there = git(repo, "ls-tree", "--name-only", base, "--", REL)
    register = ac._parse(git(repo, "show", f"{base}:{REL}")) if there else None
    return guard.lowered(register, ac._parse((repo / REL).read_bytes()))


def test_this_branch_lowers_no_class():
    assert lowered_since_the_merge_base(ROOT) == ()


def test_the_ci_test_can_fail(tmp_path):
    def commit(data):
        (tmp_path / REL).unlink(missing_ok=True) if data is None else (tmp_path / REL).write_bytes(data)
        git(tmp_path, "add", "-A")
        git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
            "commit", "-q", "--allow-empty", "-m", "c")

    git(tmp_path, "init", "-q", "-b", "work")
    (tmp_path / REL).parent.mkdir(parents=True)
    commit(as_bytes(ROWS))
    with pytest.raises(AssertionError, match="merge-base"):  # there is no origin/main
        lowered_since_the_merge_base(tmp_path)
    for base, expected in ((as_bytes(ROWS), ("act.one: lower class",)),
                           (None, ("register: missing at the merge base",)), (b"{", None)):
        commit(base)
        git(tmp_path, "update-ref", "refs/remotes/origin/main", "HEAD")
        commit(as_bytes(one(**KINDS["lower class"])))
        if expected:
            assert lowered_since_the_merge_base(tmp_path) == expected
        else:
            with pytest.raises(ac.ActionRefused):
                lowered_since_the_merge_base(tmp_path)


def python_collections(data):
    """The items of each literal, a string as itself; an f-string ``K{n}`` counts on its own, with its source line."""
    lines = data.decode("utf-8").split("\n")
    for node in ast.walk(ast.parse(data)):
        parts = {"keys": node.keys, "values": node.values} if isinstance(node, ast.Dict) else {}
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):  # also inside a call of set or frozenset
            parts = {"items": node.elts}
        for items in parts.values():
            yield tuple(item.value if isinstance(item, ast.Constant) else ast.dump(item) for item in items if item)
        if isinstance(node, ast.JoinedStr) and [getattr(part, "value", "") for part in node.values[:-1]] == ["K"]:
            yield lines[node.lineno - 1].strip()


def json_collections(value):
    if isinstance(value, dict):
        yield tuple(value)
    items = tuple(value.values()) if isinstance(value, dict) else tuple(value) if isinstance(value, list) else ()
    yield tuple(item for item in items if not isinstance(item, (dict, list)))
    for item in items:
        yield from json_collections(item)


def second_lists(root, names):
    """How often each collection with two names of one list stands in each file."""
    lists = [set(ac.load().classes), governance_evaluator.ACTION_CLASSES, steering_proposal_store.KLASSEN]
    found = Counter()
    for name in names:
        try:
            data = (root / name).read_bytes()
            held = list(python_collections(data) if name.endswith(".py") else json_collections(json.loads(data)))
        except (OSError, ValueError, SyntaxError, RecursionError) as error:
            raise AssertionError(f"{name} cannot be read: {error!r}") from error
        found.update((name, items) for items in held
                     if isinstance(items, str) or any(len(one_list.intersection(items)) > 1 for one_list in lists))
    return found


def test_there_is_no_second_list_of_classes():
    names = git(ROOT, "ls-files", "-z", "--", "*.py", "*.json").decode("utf-8").split("\0")[:-1]
    names = [name for name in names if not name.startswith(("tests/", "docs/"))]
    old = ("automatic", "gated", "forbidden")
    assert second_lists(ROOT, names) == {  # the register itself and the four places that the ADR names, each once
        (REL, tuple(GATES)): 1,
        ("scripts/lib/governance_evaluator.py", old): 1,
        ("scripts/lib/provenance_audit_views.py", old): 1,
        ("scripts/lib/safe_autonomy_cutover.py", ("total_decision_types", *old, "policy_version")): 1,
        ("scripts/lib/steering_proposal_store.py", 'KLASSEN = frozenset(f"K{n}" for n in range(1, 9))'): 1}


@pytest.mark.parametrize("name, text, count", [
    ("a.py", "x = ['outward', 'code']", 1), ("a.py", "x = ('gated', y, 'forbidden')", 1),
    ("a.py", "def f():\n    return z in {'K1', 'K8'}", 1), ("a.py", "x = {'outward': 1, **y, 'code': 2}", 1),
    ("a.py", "x = {1: 'outward', 2: 'code'}", 1), ("a.py", "x = frozenset(['gated', 'automatic'])", 1),
    ("a.py", "x = [['K1', 'K2'], ['K1', 'K2']]", 2), ("a.py", "x = {f'K{n}' for n in y}", 1),
    ("a.json", '{"a": [{"b": ["outward", "code"]}]}', 1), ("a.json", '{"K1": 1, "K2": [2]}', 1),
    ("a.json", '{"a": "gated", "b": {}, "c": "forbidden"}', 1),
    ("a.py", "x = ['outward', 'outward', 'other']", 0), ("a.json", '["code", "text"]', 0),
    ("a.py", "x = ['outward', 'gated', 'K1']", 0), ("a.py", "x = f'OK{y}'", 0),
    ("a.py", "x = ['stays_inside', 'leaves_the_house']", 0),  # the known limit of the ADR: a list in new words
])
def test_what_counts_as_a_second_list(tmp_path, name, text, count):
    (tmp_path / name).write_text(text, encoding="utf-8")
    assert sum(second_lists(tmp_path, [name]).values()) == count


@pytest.mark.parametrize("name, data", [("a.py", b"x = ["), ("a.py", b"\xff"), ("a.json", b"{"), ("gone.py", None)])
def test_a_file_that_cannot_be_read_is_red_with_its_name(tmp_path, name, data):
    if data is not None:
        (tmp_path / name).write_bytes(data)
    with pytest.raises(AssertionError, match=name):
        second_lists(tmp_path, [name])
