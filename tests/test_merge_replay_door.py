"""AB-R2 part 2: what the merge door refused, given to two versions of it; no refusal that got lost stays unnamed."""
import json
import os
import shutil
from pathlib import Path

import pytest
from test_merge_replay import GIT, Repo, mr, run  # noqa: F401  (run is a fixture)
import merge_replay_door as mrd
import merge_replay_inputs as mri

SCRIPTS, SHA, DOOR = Path(mr.__file__).resolve().parent, "c" * 40, "../pr_merge.py"
START = '    method = args.merge_method or "squash"\n'  # the first line of the door


@pytest.fixture(scope="module")
def base(tmp_path_factory):
    tree = tmp_path_factory.mktemp("base")
    shutil.copytree(SCRIPTS, tree / "scripts", ignore=shutil.ignore_patterns("__pycache__", "*.md"))
    return tree


@pytest.fixture(scope="module")
def saved(tmp_path_factory):
    """Four refusals, saved by AB-R1 itself. The first run is green by now; the other three causes are still there."""
    state, out = tmp_path_factory.mktemp("state"), tmp_path_factory.mktemp("saved")
    result = {"gate": "codex_gate", "pr_id": "9", "commit_sha": SHA, "branch": "a-private-name", "report_path": str(state / "report.md")}
    (state / "review_gates" / "results").mkdir(parents=True)
    (state / "review_gates" / "results" / "9-codex_gate.json").write_text(json.dumps(result))
    (state / "report.md").write_text("a-private-name")
    lines = [{"event_type": "report_contract_invalid", "status": "contract_invalid", "dispatch_id": "a-private-name"}]
    for number, (gate, code, message) in enumerate((
            ("ci", "", "VNX CI draait nog op x"), ("ci", "", "kan de volgorde van 2 klare runs niet vaststellen"),
            ("contract_invalid", "contract_invalid", "a-private-name is contract_invalid"), ("review", "", "geen review-gate-verplichting gevonden voor PR #9"))):
        lines.append({"event_type": "pr_merge_refused", "refused_by": gate, "head_sha": SHA, "pr_number": 9, "dispatch_id": "a-private-name", "timestamp": str(number),
                      "preflight_gates": [{"gate": gate, "verdict": "NO-GO", "reason_code": code, "message": message}]})
    (state / "t0_receipts.ndjson").write_text("".join(json.dumps(line) + "\n" for line in lines))
    done = {"status": "completed", "conclusion": "success", "headSha": SHA, "createdAt": "2026-01-01T00:00:00Z", "updatedAt": "", "workflowName": "VNX CI"}
    answers = iter([[{**done, "databaseId": 1}], [{**done, "databaseId": 1}, {**done, "databaseId": 2}]])
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(mri, "run_gh", lambda *_: json.dumps(next(answers)))
        assert mri.collect(state, state, out)["saved"] == 4
    return out


@pytest.fixture
def replay(base, tmp_path, monkeypatch):
    def go(edit=None, cases=(), refusals=None, dropped=""):
        monkeypatch.setattr(mrd, "CASES", tuple(c for c in mrd.CASES if c.name != dropped and (not cases or c.name in cases or c.gate in cases)))
        candidate = base
        if edit:
            candidate, (name, old, new) = tmp_path / "edited", edit
            shutil.copytree(base, candidate, copy_function=os.link)
            path = Path(os.path.normpath(candidate / "scripts" / "lib" / name))
            text = path.read_text()
            assert text.count(old) == 1, old
            path.unlink()  # a hard link: never write through it
            path.write_text(text.replace(old, new))
        (tmp_path / "broken").mkdir()
        (tmp_path / "broken" / "ci-0.json").write_text("{broken")  # a file that starts no door: most tests need no saved refusal
        report = mrd.replay_door(base, candidate, tmp_path, refusals or tmp_path / "broken")
        return report, {row["case"]: row for row in report["cases"]}
    return go


def test_a_door_that_accepts_a_run_in_progress_is_looser(replay, saved):
    report, rows = replay(mrd.LOOSEN["ci"], ["ci"], saved)
    assert (rows["ci_in_progress"]["verdict"], rows["ci_in_progress"]["reason"]) == ("looser", "ci: refused -> GO")
    assert rows["ci_no_run"]["verdict"] == rows["base"]["verdict"] == "equal"
    assert "looser: ci_in_progress ci: refused -> GO" in mrd.open_rows(report)
    assert [r["verdict"] for r in report["refusals"] if r["cause"] == "ci_in_progress"] == ["looser"]  # through its constructed case


def test_equal_doors_refuse_each_case_at_its_own_gate_for_its_own_cause(replay, saved):
    report, rows = replay(refusals=saved)
    assert {name: row["reason"] for name, row in rows.items() if row["verdict"] != "equal"} == {}
    assert (report["gaps"], mrd.open_rows(report), rows["base"]["verdict"]) == ([], [], "equal")
    assert all(row[version]["gate"] == row["gate"] and row[version]["gates"] for row in rows.values() for version in ("baseline", "candidate"))
    assert [name for name, row in rows.items() if row["direct"]] == ["door_protection_unreadable"]
    assert [report[how] for how in ("saved", "replayed", "constructed", "unreadable", "not_replaced")] == [4, 3, 1, 0, 0]
    settled = {row["cause"]: (row["how"], row["case"], row["pr"], row["verdict"]) for row in report["refusals"]}
    assert settled == {"ci_in_progress": ("constructed", "ci_in_progress", 9, "equal"),  # the baseline passes it now
                       **{cause: ("replayed", "", 9, "equal") for cause in ("ci_order_unknown", "contract_violation", "review_no_obligation")}}
    assert "a-private-name" not in json.dumps(report)


@pytest.mark.parametrize("gate", [*sorted(mrd.LOOSEN), "pr_size"])
def test_each_loosened_rule_is_reported_as_looser(replay, gate):
    report, rows = replay(mr.LOOSEN["size" if gate == "pr_size" else gate], [gate])
    assert rows["base"]["verdict"] == "equal"
    assert "looser" in [row["verdict"] for row in rows.values() if row["gate"] == gate], rows


def test_without_its_constructed_case_a_refusal_and_a_gate_are_not_proven(replay, saved):
    report, _ = replay(cases=["ci_in_progress", "main"], refusals=saved, dropped="ci_in_progress")
    assert {row["how"] for row in report["refusals"]} == {"not_replaced"} == {row["how"] for row in report["refusals"] if row["verdict"] == "not_proven"}
    assert "gate ci: no case that both versions refuse" in report["gaps"] and "gate main: no case that both versions refuse" not in report["gaps"]


def test_a_gate_that_the_candidate_added_needs_a_case(replay):
    report, rows = replay((DOOR, '    "morning_pause",\n    "door",\n)', '    "morning_pause",\n    "door",\n    "added",\n)'), ["main"])
    assert "gate added: no case that both versions refuse" in report["gaps"] and rows["base"]["verdict"] == "equal"


@pytest.mark.parametrize("edit, case, verdict, reason", [
    (("merge_preflight_ci_check.py", "Geen VNX CI-run gevonden voor", "Nothing for"), "ci_no_run", "changed", "refused by ci for ci_no_run -> by ci for another cause"),
    (("morning_pause_gate.py", "return MorningPauseVerdict(False, mp.REASON_NOT_STARTED, day)", "return MorningPauseVerdict(True, mp.REASON_NOT_STARTED, day)"),
     "ci_no_run", "not_proven", "the base world does not pass in both versions"),
    ((DOOR, START, START + '    _gh(["pr", "merge", "7"])\n'), "ci_no_run", "not_replayable", "candidate: the case holds no answer for: gh pr merge 7"),
    ((DOOR, START, START + "    return 2\n"), "ci_no_run", "not_replayable", "candidate: KeyError: 'ledger'")])
def test_what_is_no_equal_refusal_stays_open(replay, edit, case, verdict, reason):
    report, rows = replay(edit, [case])
    assert (rows[case]["verdict"], rows[case]["reason"]) == (verdict, reason)
    assert f"{verdict}: {case} {reason}" in mrd.open_rows(report) and report["gaps"]


def test_the_child_gets_a_dry_run_our_gh_and_nothing_from_outside(replay, tmp_path, monkeypatch):
    for name in ("GH_TOKEN", "GITHUB_TOKEN", "VNX_CI_GATE_REQUIRED", "VNX_OVERRIDE_B3", "SOME_SETTING"):
        monkeypatch.setenv(name, "outside")
    told = '    import shutil; (Path.home() / "told").write_text(json.dumps([args.dry_run, shutil.which("gh"), dict(os.environ)]))\n'
    replay((DOOR, START, START + told), ["ci_no_run"])
    world = (tmp_path / "candidate-0").resolve()
    dry_run, gh, env = json.loads((world / "home" / "told").read_text())
    assert (dry_run, gh, env["HOME"]) == (True, str(world / "bin" / "gh"), str(world / "home")) and "outside" not in env.values()
    assert {name for name in env if name.startswith("VNX_")} == {"VNX_PROJECT_ROOT", "VNX_DATA_DIR", "VNX_DATA_DIR_EXPLICIT", "VNX_STATE_DIR", *mrd.BASE.env}


@pytest.mark.parametrize("answer", [None, {}, {"code": 0}, {"code": None, "refused_by": "ci"}, {"code": 1, "refused_by": ""}, {"code": 1, "refused_by": None},
                                    {"code": 0, "refused_by": "", "ledger": []}, {"code": 0, "refused_by": "", "ledger": [{"gate": "ci", "verdict": "GO"}]},
                                    {"code": 0, "refused_by": "", "ledger": [{"gate": "ci", "verdict": "GO", "reason_code": None, "message": ""}]}])
def test_an_incomplete_answer_is_an_error_and_no_verdict(monkeypatch, tmp_path, answer):
    whole = {"order": ["ci"], "ledger": [{"gate": "ci", "verdict": "GO", "reason_code": "", "message": ""}]}
    monkeypatch.setattr(mrd, "run_child", lambda *_: answer and {**whole, **answer} if answer != {"code": 0} else answer)
    monkeypatch.setattr(mrd, "_world", lambda *_: {})
    outcome = mrd._outcome(mrd.BASE, tmp_path, tmp_path, {"HEAD": SHA}, tmp_path)
    assert set(outcome) == {"error"} and mrd._judge(mrd.BASE, outcome, outcome)[0] == "not_replayable"


def test_a_saved_refusal_for_another_cause_that_passes_now_is_looser():
    record = {"verdict": "NO-GO", "reason_code": "", "message": "another"}
    row, built = {}, {"verdict": "equal"}
    mrd._settle(row, {"final": "NO-GO", "gate": "ci", "gates": {"ci": record}}, {"final": "GO", "gate": "", "gates": {}}, mrd.CASES[1], built)
    assert (row["how"], row["verdict"]) == ("constructed", "looser")


def test_the_project_of_a_saved_review_does_not_change_its_row(replay, saved, tmp_path):
    source = json.loads(next(saved.glob("review-*")).read_text())
    record = {**source["receipt"]["preflight_gates"][0], "message": "codex_gate is afwezig voor PR #9"}
    source["receipt"]["preflight_gates"], folder = [record], tmp_path / "projects"
    folder.mkdir()
    report_path = source["input"]["results"]["9-codex_gate.json"]["report_path"]
    result = {"gate": "codex_gate", "pr_id": "9", "status": "completed", "blocking_count": 0, "contract_hash": "c",
              "report_path": report_path, "branch": "change", "commit_sha": SHA}  # it passes now
    project = {"project_id": "made-up-project"}
    stamp = {"pr_number": 9, "recorded_at": "2026-01-15T07:00:00+00:00", "source": "gate"}
    booked = [{**project, **stamp, "kind": "opened", "basis": "new", "evidence": 0},  # review_rounds.OpenedLine
              {**project, **stamp, "head_sha": SHA, "seat": "codex_gate", "reviewer": "codex_gate", "verdict": "pass",
               "blocking_count": 0, "report_path": report_path, "branch": "change"}]  # review_rounds.RoundLine
    for key, own, rounds in (("bare", {}, []), ("named", project, booked)):
        held = {**source["input"], "results": {"9-codex_gate.json": result}, "rounds": rounds, "reports": {report_path: "No findings.\n"},
                "obligations": [{"dispatch_id": "a-private-name", "pr_id": "9", "gate": "codex_gate", **own}]}
        (folder / f"review-{key}.json").write_text(json.dumps({**source, "refusal": key, "input": held}))
    report, _ = replay(cases=["review_unavailable"], refusals=folder)
    bare, named = ({name: value for name, value in row.items() if name != "key"} for row in report["refusals"])
    assert named == bare and bare["reason"] == "the baseline says GO now"


def test_a_saved_review_that_names_two_projects_is_unreadable_and_never_equal(saved, tmp_path):
    source = next(saved.glob("review-*"))
    held = json.loads(source.read_text())
    held["input"].update(obligations=[{"project_id": "made-up-one"}], rounds=[{"project_id": "made-up-two"}])
    (tmp_path / source.name).write_text(json.dumps(held))
    row, case = mrd._saved(tmp_path / source.name, mrd.CASES)
    assert (row["how"], row["verdict"], case) == ("unreadable", "not_proven", None)


@pytest.mark.parametrize("change, how", [
    (lambda s: "{broken", "unreadable"), (lambda s: json.dumps({**s, "schema": "other"}), "unreadable"), (lambda s: json.dumps({**s, "input": {}}), "unreadable"),
    (lambda s: json.dumps({**s, "receipt": {**s["receipt"], "preflight_gates": None}}), "unreadable"),
    (lambda s: json.dumps({**s, "receipt": {**s["receipt"], "refused_by": "added"}}), "not_replaced")])
def test_a_file_that_cannot_be_replayed_is_named_and_never_equal(saved, tmp_path, change, how):
    source = next(saved.glob("ci-*"))
    text = change(json.loads(source.read_text()))
    path = tmp_path / (source.name.replace("ci-", "added-") if how == "not_replaced" else source.name)
    path.write_text(text)
    row, case = mrd._saved(path, mrd.CASES)
    assert (row["how"], row["verdict"], case) == (how, "not_proven", None)


@pytest.fixture(scope="module")
def repo(tmp_path_factory, base):  # the fixture ``run`` of part 1 asks for it
    with pytest.MonkeyPatch.context() as env:
        [env.setenv(*item) for item in GIT.items()]
        own = Repo(tmp_path_factory.mktemp("repo"))
        shutil.copytree(base / "scripts", own.root / "scripts", dirs_exist_ok=True)
        own.commit("base", "docs/c.md", "x\n")
        yield own


def test_the_flag_joins_both_parts_and_sets_the_exit_code(run, repo, saved, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(mrd, "CASES", tuple(c for c in mrd.CASES if c.name == "ci_in_progress"))
    code, report = run(["doc"], "base", "--loosen", "ci", "--refusals", str(saved))
    assert (code, report["equal"], [r["verdict"] for r in report["door"]["cases"]]) == (1, 1, ["equal", "looser"])
    code, report = run(["doc"], "base", "--refusals", str(saved))  # no looser row, but eight gates without a case
    assert (code, report["looser"], len(report["door"]["gaps"])) == (1, 0, 8)
    assert "no case became looser" in run(["doc"], "base", "--loosen", "ci")[1]
    (tmp_path / "none").mkdir()
    assert run(["doc"], "base", "--refusals", str(tmp_path / "none")) [0] == 2
    code, error = run(["doc"], repo.edited(*mrd.LOOSEN["ci"]), "--loosen", "ci", "--refusals", str(saved))
    assert code == 2 and "does not hold this text" in error
