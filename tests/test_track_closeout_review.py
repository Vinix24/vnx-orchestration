"""`track_review` of `vnx objective closeout` (CG-3). Only the gh calls are replaced (FakeGithub)."""
import json

import pytest
from test_track_closeout import (PROJECT, TRACK, FakeGithub, _build_state, _by_name, _fingerprint, _merged, _run,
                                 _sql, _track, planning_cli, track_closeout)

A, B, C, E, BASE = "1" * 16, "2" * 16, "3" * 16, "4" * 16, "0" * 16
LIGHT, ARCHITECTURE = '{"plan_scope": "light"}', '{"plan_scope": "architecture"}'


@pytest.fixture()
def repo(monkeypatch):
    """PR 10 merged first (A, first parent BASE), PR 11 after it; its parent is a merge of another track."""
    gh = FakeGithub(monkeypatch, runs=[_run(B)], pr={
        n: _merged(sha, f"2026-01-0{n - 8}T00:00:00Z") for n, sha in ((10, A), (11, B), (12, C))})
    gh.files = {n: [[{"filename": f"scripts/{n}.py"}]] for n in (10, 11, 12)}
    gh.parents = {A: [{"sha": BASE}, {"sha": C}], B: [{"sha": "9" * 16}]}
    return gh


@pytest.fixture()
def state(tmp_path, repo):
    sd = _build_state(tmp_path)
    _track(sd, pr_ref="#11,#10")
    _sql(sd, "UPDATE tracks SET metadata_json = ?", (ARCHITECTURE,))
    return sd


def _finding(sd, stage=False):
    return _by_name(track_closeout.run_closeout(sd, PROJECT, TRACK, stage_review=stage))["track_review"]["findings"][0]


def _block(word, *levels):
    findings = [{"severity": level} for level in levels]
    return f"```json\n{json.dumps({'verdict': word, 'findings': findings})}\n```\n"


def _report(sd, dispatch_id, text):
    (sd.parent / "unified_reports").mkdir(exist_ok=True)
    (sd.parent / "unified_reports" / f"{dispatch_id}.md").write_text(text, encoding="latin-1")


def _specs(sd):
    return list((sd.parent / "dispatches").glob("*/*/dispatch-spec.json"))


@pytest.mark.parametrize("metadata,entry,expected", [
    (LIGHT, {}, None), (ARCHITECTURE, {}, "plan scope architecture (stored)"),
    ('{"plan_scope": "odd"}', {}, "plan scope architecture (unreadable)"),
    ("{broken", {}, "plan scope architecture (unreadable)"),
    (LIGHT, {"filename": "schemas/x.sql"}, "security path schemas/x.sql"),
    (LIGHT, {"previous_filename": "schemas/x.sql"}, "security path schemas/x.sql"),
    (LIGHT, "no policy", "a security path policy that cannot be read (pr_size_config_unreadable)")])
def test_an_architecture_track_a_security_path_or_doubt_needs_a_seat(state, repo, monkeypatch, metadata, entry, expected):
    _sql(state, "UPDATE tracks SET metadata_json = ?", (metadata,))
    if entry == "no policy":
        monkeypatch.setattr("config_store_db.read_config", None)
    else:
        repo.files[11][0][0].update(entry)
    found = _finding(state, stage=True)
    assert found["status"] == ("unmeasured" if expected else "pass") and bool(_specs(state)) is bool(expected)
    assert (f"seat asked for {expected}" if expected else "light track without a security path") in found["detail"]


@pytest.mark.parametrize("change", [{"mergeCommit": None}, {"mergedAt": "soon"}, {"changedFiles": 2},
                                    {"changedFiles": None}, {"state": "OPEN"}, {"state": None}, "files", "parents"])
def test_unreadable_range_is_unmeasured_and_stages_nothing(state, repo, change):
    repo.pr[10].update(change) if isinstance(change, dict) else getattr(repo, change).clear()
    assert _finding(state, stage=True)["status"] == "unmeasured" and _specs(state) == []


def test_only_the_flag_stages_one_masked_read_only_dispatch_for_the_files_of_the_track(state, capsys):
    secret = "ghp_" + "Z" * 30
    _sql(state, "UPDATE tracks SET goal_state = ?", (f"line one\nuse {secret}",))
    before = _fingerprint(state)
    assert "nothing was staged" in _finding(state)["detail"] and _fingerprint(state) == before
    planning_cli.main(["objective", "closeout", TRACK, "--stage-review", "--project-id", PROJECT, "--state-dir", str(state)])
    spec = json.loads((spec_file := _specs(state)[0]).read_text())
    assert spec["dispatch_id"] in capsys.readouterr().out and spec["role"] == "code-reviewer"
    assert spec["track_id"] == TRACK and {p["access"] for p in spec["dispatch_paths"]} == {"read"}
    text = (spec_file.parent / "instruction.md").read_text()
    assert f"git diff {BASE} {B} -- scripts/10.py scripts/11.py\n" in text
    assert secret not in text and "> line one\n> use <secret>" in text
    found = _finding(state, stage=True)
    assert f"range {BASE}..{B}; files scripts/10.py, scripts/11.py" in found["detail"] and len(_specs(state)) == 1
    spec_file.parents[1].rename(state.parent / "dispatches" / "completed")
    assert _finding(state, stage=True)["id"] == found["id"] == spec["dispatch_id"] and len(_specs(state)) == 1


def test_a_refused_staging_is_unmeasured_and_says_why(state, tmp_path):
    (tmp_path / "dispatches").mkdir()
    (tmp_path / "dispatches" / "pending").symlink_to(tmp_path.parent)
    assert "refusing to stage" in _finding(state, stage=True)["detail"]


@pytest.mark.parametrize("text,expected", [
    (_block("pass"), "pass"), (_block("pass", "info", "warning"), "pass"), (_block("pass", "error"), "fail"),
    (_block("fail"), "fail"), (_block("blocked"), "fail"), (_block("pass", "odd"), "unmeasured"),
    (_block("pass", None), "unmeasured"), (_block(None), "unmeasured"), (_block("approve"), "unmeasured"),
    ('{"verdict": "pass"}', "unmeasured"), ('{"verdict": "pass", "findings": ["x"]}', "unmeasured"),
    ("no verdict", "unmeasured"), ("\xff", "unmeasured"), ("---\nexit_code: 1\n---\n" + _block("pass"), "unmeasured")])
def test_the_verdict_of_the_staged_dispatch_decides(state, text, expected):
    staged = _finding(state, stage=True)
    assert "no report yet" in staged["detail"]
    _report(state, staged["id"], text)
    assert _finding(state)["status"] == expected


def test_a_pass_nobody_staged_or_for_an_older_range_does_not_count(state):
    old = _finding(state)["id"]
    _report(state, old, _block("pass"))
    assert _finding(state)["status"] == "unmeasured"
    assert _finding(state, stage=True)["status"] == "pass"
    _sql(state, "UPDATE tracks SET pr_ref = '#10,#11,#12'")
    found = _finding(state)
    assert found["status"] == "unmeasured" and found["id"] != old and found["head"] == C


def _rebased(repo, of_first_pr):
    """PR 10 landed by rebase as E then A on main; ``of_first_pr`` are the commits GitHub lists for it."""
    repo.pr[10]["commits"] = [{}, {}]
    repo.parents.update({A: [{"sha": E}], E: [{"sha": BASE}], BASE: [{"sha": C}]})
    repo.pulls = {sha: [{"number": 10}] for sha in of_first_pr}


@pytest.mark.parametrize("of_first_pr,under", [([E], []), ([E], [{"number": 9}]), ([], [])])
def test_the_range_starts_before_every_commit_of_a_rebased_first_pr(state, repo, of_first_pr, under):
    _rebased(repo, of_first_pr)
    repo.pulls[BASE] = under
    assert _finding(state)["base"] == (BASE if of_first_pr else E)  # E unlisted: a direct push or a squash parent


def test_a_merge_commit_asks_for_no_pull_requests_of_its_parents(state, repo):
    repo.pulls = None  # any such call would fail the range
    assert _finding(state)["base"] == BASE


@pytest.mark.parametrize("broken", [
    {"pulls": None}, {"pulls": {}}, {"pulls": [{}]}, {"pulls": [{"number": "10"}]}, {"pulls": [{"number": 9}] * 100},
    {"pulls": [{"number": 10}]}, {"commits": None}, {"commits": []}, {"commits": 2}, {"parents": None},
    {"parents": []}])
def test_a_walk_that_cannot_find_main_is_unmeasured_and_stages_nothing(state, repo, broken):
    _rebased(repo, [E])
    if "pulls" in broken:
        repo.pulls[BASE] = broken["pulls"]  # [10] here is a third commit of a PR of two
    elif "parents" in broken:
        repo.parents[E] = broken["parents"]
    else:
        repo.pr[10].update(broken)
    assert _finding(state, stage=True)["status"] == "unmeasured" and _specs(state) == []
