"""single_vendor_bar: the bar of ADR-131 decision 8 is read fail-closed and measured on the calibration set."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "scripts" / "lib"), str(ROOT / "tests")]
import vendor_policy  # noqa: E402
from test_review_calibration_score import CASES as PAIR, RIGHT, cli, finding, rcs, record, seed  # noqa: E402

MODULE, CONFIG = ROOT / "scripts" / "lib" / "single_vendor_bar.py", ROOT / "configs" / "single_vendor_bar.json"
SET, OTHER = "a" * 64, "b" * 64
ENTRY = {"set_digest": SET, "cases": 10, "stack_caught": 3, "seat2_caught": 3, "models": ["m-1", "m-2"],
         "decision": "operator decision 2027-01-01"}
FAULTS, CLEAN = [f"A{n}" for n in range(1, 7)], [f"C{n}" for n in range(1, 5)]
CASES = [{**PAIR[0], "id": name} for name in FAULTS] + [{**PAIR[1], "id": name} for name in CLEAN]
DIGEST = rcs.make_lock(0, CASES)["set_digest"]
ARGS = ("compare", "--month", "2026-12", "--stack", "stub-a,stub-b", "--seat2", "stub-two")
UNREAD = "concurrent, in words nobody read yet"


def svb():
    assert MODULE.is_file(), "single_vendor_bar.py is not built"
    import single_vendor_bar
    return single_vendor_bar


def read_text(tmp_path, text, digest=SET):
    (tmp_path / "bar.json").write_bytes(text if isinstance(text, bytes) else text.encode())
    return svb().read("openai", set_digest=digest, config=tmp_path / "bar.json")


@pytest.mark.parametrize("change,reason", [
    ({}, None), ({"stack_caught": 4}, None), ({"cases": 3}, None),
    ({"stack_caught": 2}, "bar_not_met"), ({"stack_caught": 0, "seat2_caught": 0}, "bar_not_met"),
    ({"stack_caught": 3, "seat2_caught": 0}, "bar_not_met"), ({"set_digest": OTHER}, "bar_other_set")])
def test_a_readable_entry_is_met_or_says_why_not(tmp_path, change, reason):
    bar = read_text(tmp_path, json.dumps({"openai": {**ENTRY, **change}}))
    assert (bar.met, bar.reason, bar.models) == (reason is None, reason, ("m-1", "m-2"))


WRONG = [(key, value) for key in ("cases", "stack_caught", "seat2_caught") for value in (None, True, "3", 3.0, -1, [])]
WRONG += [(key, value) for key in ("set_digest", "decision") for value in (None, True, 3, "", "  ", ["x"])]
WRONG += [("models", value) for value in (None, True, "m-1", [], [""], [None], ["m-1", "m-1"], ["m-1", " m-1"], {})]
WRONG += [("cases", 0), ("cases", 2), ("stack_caught", 11), ("seat2_caught", 11), ("extra", 1),
          ("decision", "fill in: a name"), ("models", ["m-1", "Fill in: the other"])]


@pytest.mark.parametrize("key,value", WRONG)
def test_a_wrong_value_is_unreadable(tmp_path, key, value):
    bar = read_text(tmp_path, json.dumps({"openai": {**ENTRY, key: value}}))
    assert (bar.met, bar.reason, bar.models) == (False, "bar_unreadable", ())


@pytest.mark.parametrize("key", sorted(ENTRY))
def test_a_missing_or_repeated_key_is_unreadable(tmp_path, key):
    entry = {k: v for k, v in ENTRY.items() if k != key}
    assert read_text(tmp_path, json.dumps({"openai": entry})).reason == "bar_unreadable"
    twice = json.dumps({"openai": ENTRY})[:-2] + f', "{key}": {json.dumps(ENTRY[key])}}}}}'
    assert json.loads(twice) == {"openai": ENTRY}  # JSON itself sees nothing wrong
    assert read_text(tmp_path, twice).reason == "bar_unreadable"


@pytest.mark.parametrize("text,reason", [
    ("{}", "bar_missing"), (json.dumps({"anthropic": ENTRY}), "bar_missing"),
    ("", "bar_unreadable"), ('{"openai": ', "bar_unreadable"), ("[]", "bar_unreadable"), ("null", "bar_unreadable"),
    ('{"openai": null}', "bar_unreadable"), ('{"openai": []}', "bar_unreadable"), (b"\xff{}", "bar_unreadable"),
    ('{"anthropic": NaN}', "bar_unreadable"), pytest.param("[" * 200000, "bar_unreadable", id="too deep"),
    (json.dumps({"openai": {**ENTRY, "cases": 0, "stack_caught": 0, "seat2_caught": 0}}), "bar_unreadable"),
    (f'{{"openai": {{}}, "openai": {json.dumps(ENTRY)}}}', "bar_unreadable")])
def test_a_file_without_a_usable_entry_is_below_the_bar(tmp_path, text, reason):
    bar = read_text(tmp_path, text)
    assert (bar.met, bar.reason, bar.models) == (False, reason, ())


def test_no_file_is_missing_and_one_that_cannot_be_opened_is_unreadable(tmp_path):
    assert svb().read("openai", set_digest=SET, config=tmp_path / "none.json").reason == "bar_missing"
    assert svb().read("openai", set_digest=SET, config=tmp_path).reason == "bar_unreadable"


def test_the_committed_config_names_known_vendors_with_readable_entries():
    assert CONFIG.is_file(), "the config is not committed"
    lock = ROOT / rcs.SET_DIR / f"v{rcs._current(ROOT)}" / "lock.json"
    for vendor in json.loads(CONFIG.read_text()):
        assert vendor in vendor_policy.VENDORS
        bar = svb().read(vendor, set_digest=json.loads(lock.read_text())["set_digest"], config=CONFIG)
        assert bar.reason != "bar_unreadable", vendor


def test_read_works_where_the_calibration_cannot_be_imported(tmp_path):
    assert MODULE.is_file(), "single_vendor_bar.py is not built"
    (tmp_path / "scripts" / "lib").mkdir(parents=True)
    (tmp_path / "scripts" / "lib" / MODULE.name).write_bytes(MODULE.read_bytes())
    (tmp_path / "bar.json").write_text(json.dumps({"openai": ENTRY}))
    code = ("import sys, importlib.util as u; sys.path.insert(0, 'scripts/lib'); import single_vendor_bar as b; "
            "from pathlib import Path; assert u.find_spec('review_calibration_score') is None; "
            f"print(b.read('openai', set_digest='{SET}', config=Path('bar.json')).met)")
    proc = subprocess.run([sys.executable, "-I", "-c", code], cwd=tmp_path, capture_output=True, text=True)
    assert proc.stdout == "True\n", proc.stderr


@pytest.fixture
def env(tmp_path):
    """A locked set of six faults and four clean heads, where a person read RIGHT as right on every fault."""
    folder = tmp_path / "repo" / rcs.SET_DIR
    (folder / "v1").mkdir(parents=True)
    rcs.write_snapshot(folder / "v1", 1, CASES)
    (folder / "CURRENT").write_text("v1\n")
    (tmp_path / "state" / "review_calibration").mkdir(parents=True)
    seed(tmp_path, *({"case_digest": rcs.digest(case), "diagnosis": "right",
                      "finding_digest": hashlib.sha256(RIGHT.encode()).hexdigest()} for case in CASES[:6]),
         name="confirmations")
    return tmp_path


def row(seat, case, *messages, **extra):
    fields = {"seat": seat, "dataset_digest": DIGEST, **extra}
    return {**record(f"{seat}-{case}", case, [finding(text) for text in messages]), **fields}


def side(seat, *caught, skip=()):
    return [row(seat, case, *([RIGHT] if case in caught else [])) for case in FAULTS + CLEAN if case not in skip]


def run(env, *rows, stack=("stub-a", "stub-b"), seat2="stub-two"):
    seed(env, *rows)
    return svb().compare(env / "state", env / "repo", "2026-12", stack=stack, seat2=seat2)


A, B, TWO = side("stub-a", "A1"), side("stub-b", "A2"), side("stub-two", "A3", "A4")
THREE = side("stub-two", "A3", "A4", "A5")


@pytest.mark.parametrize("rows,expected", [
    (A + B + TWO, (10, 2, 2, 0, "met", None)),  # two seats that each catch another fault add up
    (A + B + THREE, (10, 2, 3, 0, "not_met", None)),  # one short
    (A + side("stub-b", "A1") + TWO, (10, 1, 2, 0, "not_met", None)),  # the same fault twice is one fault
    (side("stub-a", "A1", skip=("A5",)) + B + THREE, (9, 2, 2, 0, "met", None)),  # A5 counts for neither side
    (side("stub-a", "A1", skip=("C1", "C2")) + B + TWO, (8, 2, 2, 0, "met", None)),  # exactly 80%
    (side("stub-a", "A1", skip=("C1",)) + side("stub-b", "A2", skip=("C2", "C3")) + TWO,
     (7, 2, 2, 0, "no_result", "too_few_completed")),  # each seat has 80%, the stack together has not
    (side("stub-a", "A1", skip=("C1", "C2")) + B + side("stub-two", "A3", "A4", skip=("C3", "C4")),
     (6, 2, 2, 0, "no_result", "too_few_completed")),  # each side has 80%, and only 6 cases are in both
    (A + B + side("stub-two"), (10, 2, 0, 0, "no_result", "seat2_caught_nothing")),
    (A + B + THREE + [row("stub-a", "A6", RIGHT, repeat=2)], (10, 2, 3, 0, "not_met", None)),
    (side("stub-a", "A1", skip=("A5",)) + B + THREE + [row("stub-a", "A5", RIGHT, repeat=2)],
     (9, 2, 2, 0, "met", None)),  # a case with only repeat 2 is not completed
    (A + B + THREE + [row("stub-a", "A6", RIGHT)], (10, 2, 3, 0, "not_met", None)),  # a second record of repeat 1
    (A + B + THREE + [row("stub-a", "A6", UNREAD, repeat=2)], (10, 2, 3, 0, "not_met", None)),
    ([row("stub-a", "A6", RIGHT, month="2026-11")] + A + B + THREE, (10, 2, 3, 0, "not_met", None)),
    ([row("stub-a", "C1", UNREAD)] + A + B + TWO, (10, 2, 2, 0, "met", None)),  # a false alarm on a clean case
    ([row("stub-a", "A6", UNREAD)] + A + B + TWO, (10, 2, 2, 1, "no_result", "findings_open")),
    ([row("stub-two", "A6", UNREAD)] + A + B + TWO, (10, 2, 2, 1, "no_result", "findings_open")),
    ([row("stub-a", "A2", UNREAD)] + A + B + TWO, (10, 2, 2, 0, "met", None)),  # stub-b already caught A2
    (A + B + TWO + [row("stub-x", "A1", findings=None)], (10, 2, 2, 0, "no_result", "record_unscored")),
    (A + B + TWO + [row("stub-a", "A6", RIGHT, repeat=True)], (10, 2, 2, 0, "no_result", "record_unscored")),
    (A + B + TWO + [row(None, "A6", RIGHT)], (10, 2, 2, 0, "no_result", "record_unscored")),
    (A + B + [{**r, "outcome": "timeout"} for r in TWO], (0, 0, 0, 0, "no_result", "too_few_completed"))])
def test_compare(env, rows, expected):
    found = run(env, *rows)
    assert (found.set_digest, found.total) == (DIGEST, 10)
    assert (found.cases, found.stack_caught, found.seat2_caught, found.open_findings, found.result,
            found.reason) == expected


def test_a_record_of_another_set_in_the_repository_does_not_count(env):
    older = env / "repo" / rcs.SET_DIR / "v2"
    older.mkdir()
    rcs.write_snapshot(older, 2, CASES[:-1])
    other = json.loads((older / "lock.json").read_text())["set_digest"]
    found = run(env, row("stub-a", "A6", RIGHT, dataset_digest=other), *A, *B, *THREE)
    assert (found.stack_caught, found.result) == (2, "not_met")


@pytest.mark.parametrize("stack", [(), ("",), ("stub-a", "stub-a"), ("stub-a", "stub-two")])
def test_an_invalid_stack_has_no_result_and_no_counts(env, stack):
    found = run(env, *A, *B, *TWO, stack=stack)
    assert (found.cases, found.stack_caught, found.result, found.reason) == (None, None, "no_result", "stack_invalid")


def test_the_command_prints_an_entry_that_a_person_has_to_finish_and_writes_nothing(env, tmp_path):
    seed(env, *A, *B, *TWO)
    files = [CONFIG, *(env / "state").rglob("*.ndjson")]
    before = [path.read_bytes() for path in files]
    proc = cli(env, *ARGS)
    assert proc.returncode == 0, proc.stderr
    counts, _, text = proc.stdout.partition("\n")
    assert counts == "result=met reason=None total=10 cases=10 stack_caught=2 seat2_caught=2 open_findings=0"
    entry, models, decision = json.loads(text), ["m-1"], "operator decision"
    for change, reason in (({}, "bar_unreadable"), ({"models": models}, "bar_unreadable"),
                           ({"decision": decision}, "bar_unreadable"), ({"models": models, "decision": decision}, None)):
        assert read_text(tmp_path, json.dumps({"openai": {**entry, **change}}), DIGEST).reason == reason
    assert [path.read_bytes() for path in files] == before
    assert sorted(p.name for p in (env / "state").rglob("*.*")) == ["confirmations.ndjson", "runs.ndjson"]


def test_the_command_exits_1_without_a_result_and_refuses_what_it_cannot_read(env):
    seed(env, *A, *B)
    proc = cli(env, *ARGS)
    assert (proc.returncode, "reason=too_few_completed" in proc.stdout, "{" in proc.stdout) == (1, True, False)
    assert "month_invalid" in cli(env, "compare", "--month", "2026-1", *ARGS[3:]).stderr
    (env / "repo" / rcs.SET_DIR / "v1" / "cases.json").write_text(json.dumps(CASES[:-1]))
    proc = cli(env, *ARGS)
    assert (proc.returncode, proc.stdout, "set_drift" in proc.stderr) == (1, "", True)
