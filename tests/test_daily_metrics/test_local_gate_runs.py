"""ADR-097 M9: local gate readers (seocrawler-v2, mission-control) and the local envelope."""
import json
import shutil
import subprocess
from pathlib import Path
from datetime import date, datetime, timezone

import pytest

from daily_metrics.sources import ci_runs, local_gate_runs as lg

REAL_CHECKOUT_ROOTS = lg.checkout_roots
NOW = datetime(2026, 12, 3, 12, tzinfo=timezone.utc)
DAY = date(2026, 12, 1)
SHA = "a" * 40
SEO_REPO = "Vinix24/SEOcrawler_v2"
MC_HEADER = f"repo=Vinix24/mission-control pr=1457 sha={SHA} branch=dispatch/D-1 ts=2026-12-01T10-00-00Z"


@pytest.fixture(autouse=True)
def plain_checkout(monkeypatch):
    """Fixture roots are plain directories; the git-worktree tests restore the real lookup."""
    monkeypatch.setattr(lg, "checkout_roots", lambda root, issues: [Path(root)])


def seo_log(root, utc="20261201T100000Z", label="HEAD", verdict="GREEN", sha=SHA, phases=("serieel", "parallel"),
            xml=None, status=True):
    folder = root / "claudedocs" / "local_ci_evidence"
    folder.mkdir(parents=True, exist_ok=True)
    stem = f"local_ci_full_{utc}_{label}_{sha[:8]}"
    lines = ["Local CI gate — merge authority", f"profile=full  label={label}  sha={sha[:8]}  utc={utc}  python=3.12",
             f"cwd={root}"]
    if status:
        lines.append(f"commit-status gepost: local-ci-gate=pending op {sha} ({SEO_REPO}).")
    for number, phase in enumerate(phases, 1):
        lines.append(f"fase {number} ({phase}): {folder / (stem + '_' + phase + '_junit.xml')}")
    if verdict:
        lines.append(f"GATE: {verdict} (full profile) — x (HEAD @ {sha[:8]}).")
    (folder / f"{stem}.log").write_text("\n".join(lines) + "\n")
    for phase in phases:
        body = (xml or {}).get(phase, '<testsuites><testsuite tests="2">'
                                      '<testcase classname="tests.t.TestA" name="test_one"><failure/></testcase>'
                                      '<testcase classname="tests.t" name="test_two"/></testsuite></testsuites>')
        if body is not None:
            (folder / f"{stem}_{phase}_junit.xml").write_text(body)
    return folder / f"{stem}.log"


def review(root, pr=7, head=SHA, repo=SEO_REPO, name=None):
    folder = root / "claudedocs" / "reviews"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / (name or f"pr-{pr}-{head[:7]}-codex.md")).write_text(
        f"# External review — PR #{pr} (codex)\n\n- repo: `{repo}`\n- head: `{head}`\n")


def mc_log(root, header=MC_HEADER, verdict="✅ GROEN — ok", folder="gate-runs", name="a.log"):
    path = root / ".vnx-data" / folder
    path.mkdir(parents=True, exist_ok=True)
    lines = ["gate_report.sh run", header, "lint ok"] + ([verdict] if verdict else [])
    (path / name).write_text("\n".join(lines) + "\n")
    return path / name


def run(project, root, reports=None):
    return lg.write_local_runs(project, DAY, DAY, now=NOW, project_root=root, state_dir=root / "state",
                               reports_dir=reports or root / "none", beacon=False)


def stored(root):
    return [json.loads(line) for line in (root / "state" / "ci_runs.ndjson").read_text().splitlines()]


def test_seo_green_record_with_failed_tests_from_both_phases(tmp_path):
    seo_log(tmp_path)
    review(tmp_path)
    result = run("seocrawler-v2", tmp_path)
    record = stored(tmp_path)[0]
    assert (result["invocations_seen"], result["records"], result["written"]) == (1, 1, 1)
    assert record["gate"] == "local" and record["pr_id"] == 7 and record["repository"] == SEO_REPO
    assert record["run_attempt"] is None and record["run_attempt_unknown_reason"] == "local_gate_unmapped"
    assert record["conclusion"]["value"] == "success"
    assert record["failed_tests"]["value"] == ["tests/t.py::TestA::test_one"]
    for name in ("wall_seconds", "queue_seconds", "critical_path_job", "retry_pass_tests"):
        assert record[name] == {"value": None, "source": record[name]["source"], "unknown_reason": "local_gate_unmapped"}


def test_seo_red_gate_is_failure(tmp_path):
    seo_log(tmp_path, verdict="RED")
    review(tmp_path)
    run("seocrawler-v2", tmp_path)
    assert stored(tmp_path)[0]["conclusion"]["value"] == "failure"


def test_seo_pending_log_has_no_record(tmp_path):
    seo_log(tmp_path, verdict=None)
    review(tmp_path)
    result = run("seocrawler-v2", tmp_path)
    assert result["records"] == 0 and result["skipped"] == {"no_terminal_verdict": 1}
    assert result["coverage"] == "complete" and not (tmp_path / "state" / "ci_runs.ndjson").read_text()


def test_seo_missing_junit_phase_leaves_failed_tests_unknown(tmp_path):
    seo_log(tmp_path, xml={"parallel": None})
    review(tmp_path)
    run("seocrawler-v2", tmp_path)
    field = stored(tmp_path)[0]["failed_tests"]
    assert field["value"] is None and field["unknown_reason"] == "local_gate_unmapped"


def test_seo_truncated_junit_is_unmapped_not_empty(tmp_path):
    seo_log(tmp_path, phases=("serieel",), xml={"serieel": "<testsuites><testsuite><testcase"})
    review(tmp_path)
    run("seocrawler-v2", tmp_path)
    assert stored(tmp_path)[0]["failed_tests"]["value"] is None


PASSING = '<testcase classname="tests.t" name="test_ok"/>'
FAILING = '<testcase classname="tests.t.TestA" name="test_bad"><failure/></testcase>'


@pytest.mark.parametrize("body, expected", [
    ('<testsuites><testsuite tests="2" failures="1" errors="0"/></testsuites>', None),
    (f'<testsuites><testsuite tests="1" failures="1">{PASSING}</testsuite></testsuites>', None),
    ('<testsuites><testsuite tests="0"></testsuite></testsuites>', None),
    (f'<testsuites><testsuite tests="2" failures="1">{FAILING}{PASSING}</testsuite></testsuites>',
     {"tests/t.py::TestA::test_bad"}),
])
def test_junit_counts_must_be_accounted_for(tmp_path, body, expected):
    seo_log(tmp_path, phases=("serieel",), xml={"serieel": body})
    review(tmp_path)
    xml_file = next((tmp_path / "claudedocs" / "local_ci_evidence").glob("*_junit.xml"))
    assert lg.junit_failures(xml_file) == expected
    run("seocrawler-v2", tmp_path)
    value = stored(tmp_path)[0]["failed_tests"]["value"]
    assert value == (None if expected is None else sorted(expected))


def test_seo_clean_suite_is_a_known_empty_list(tmp_path):
    ok = '<testsuites><testsuite tests="1"><testcase classname="tests.t" name="test_ok"/></testsuite></testsuites>'
    seo_log(tmp_path, phases=("serieel",), xml={"serieel": ok})
    review(tmp_path)
    run("seocrawler-v2", tmp_path)
    field = stored(tmp_path)[0]["failed_tests"]
    assert field["value"] == [] and field["unknown_reason"] is None


def test_seo_unlinked_invocation_is_counted_not_recorded(tmp_path):
    seo_log(tmp_path)
    review(tmp_path, head="b" * 40)  # another head
    result = run("seocrawler-v2", tmp_path)
    assert result["records"] == 0 and result["skipped"] == {"unlinked": 1}


def test_seo_ambiguous_pr_is_not_recorded(tmp_path):
    seo_log(tmp_path)
    review(tmp_path, pr=7)
    review(tmp_path, pr=8, name="pr-8-x.md")
    assert run("seocrawler-v2", tmp_path)["skipped"] == {"ambiguous_pr": 1}


def test_seo_pr_never_comes_from_the_log_name(tmp_path):
    seo_log(tmp_path, label="gate-999-n1")
    review(tmp_path, pr=7)
    run("seocrawler-v2", tmp_path)
    assert stored(tmp_path)[0]["pr_id"] == 7


def test_seo_other_repository_review_does_not_link(tmp_path):
    seo_log(tmp_path)
    review(tmp_path, repo="Vinix24/other")
    assert run("seocrawler-v2", tmp_path)["skipped"] == {"unlinked": 1}


def test_seo_outside_window_is_ignored(tmp_path):
    seo_log(tmp_path, utc="20261130T100000Z")
    review(tmp_path)
    assert run("seocrawler-v2", tmp_path)["invocations_seen"] == 0


def test_seo_copy_of_the_same_invocation_counts_once(tmp_path, monkeypatch):
    seo_log(tmp_path)
    review(tmp_path)
    copy = tmp_path / "copy"
    shutil.copytree(tmp_path / "claudedocs", copy / "claudedocs")
    monkeypatch.setattr(lg, "checkout_roots", lambda root, issues: [tmp_path, copy])
    found, counts, issues = lg.read_invocations("seocrawler-v2", tmp_path, DAY, DAY, tmp_path / "none")
    assert len(found) == 1 and counts["duplicate_copies"] == 1 and issues == []


def test_mc_record_with_end_marker_has_wall_seconds(tmp_path):
    mc_log(tmp_path)
    outer = tmp_path / "outer"
    outer.mkdir()
    (outer / "poort.log").write_text(f"start\n{MC_HEADER}\nGROEN\ngate-rc=0 einde 2026-12-01T10:12:25Z\n")
    run("mission-control", tmp_path, outer)
    record = stored(tmp_path)[0]
    assert record["pr_id"] == 1457 and record["conclusion"]["value"] == "success"
    assert record["wall_seconds"]["value"] == 745.0
    assert record["failed_tests"]["unknown_reason"] == "local_gate_unmapped"
    assert record["run_id"].startswith("local:mission-control:gate_report:")


def test_mc_without_end_marker_wall_is_unmapped(tmp_path):
    mc_log(tmp_path)
    run("mission-control", tmp_path)
    assert stored(tmp_path)[0]["wall_seconds"]["unknown_reason"] == "local_gate_unmapped"


def test_mc_outer_log_with_two_invocations_gives_no_wall(tmp_path):
    mc_log(tmp_path)
    outer = tmp_path / "outer"
    outer.mkdir()
    other = MC_HEADER.replace("10-00-00Z", "11-00-00Z")
    (outer / "poort.log").write_text(f"{MC_HEADER}\n{other}\ngate-rc=0 einde 2026-12-01T11:12:25Z\n")
    run("mission-control", tmp_path, outer)
    assert stored(tmp_path)[0]["wall_seconds"]["value"] is None


def test_mc_red_and_pending(tmp_path):
    mc_log(tmp_path, verdict="❌ ROOD — fix", name="red.log")
    mc_log(tmp_path, header=MC_HEADER.replace("10-00-00Z", "11-00-00Z"), verdict=None, name="pending.log")
    result = run("mission-control", tmp_path)
    assert result["records"] == 1 and result["skipped"] == {"no_terminal_verdict": 1}
    assert stored(tmp_path)[0]["conclusion"]["value"] == "failure"


def test_mc_outer_and_inner_copies_are_one_record(tmp_path):
    mc_log(tmp_path, name="one.log")
    mc_log(tmp_path, name="copy.log")
    result = run("mission-control", tmp_path)
    assert result["records"] == 1 and result["skipped"]["duplicate_copies"] == 1


def test_mc_same_second_conflict_is_a_beacon_line_not_two_records(tmp_path):
    mc_log(tmp_path, name="green.log")
    mc_log(tmp_path, verdict="❌ ROOD", name="red.log")
    result = run("mission-control", tmp_path)
    assert result["records"] == 0 and result["coverage"] == "incomplete"
    assert any("conflicting copies" in issue for issue in result["issues"])


def test_mc_unreadable_log_is_visible(tmp_path):
    path = mc_log(tmp_path)
    path.write_bytes(b"")
    path.chmod(0)
    try:
        result = run("mission-control", tmp_path)
    finally:
        path.chmod(0o644)
    assert result["skipped"].get("unreadable") == 1 and result["coverage"] == "incomplete"


def test_rerun_is_idempotent(tmp_path):
    mc_log(tmp_path)
    assert run("mission-control", tmp_path)["written"] == 1
    assert run("mission-control", tmp_path)["written"] == 0
    assert len(stored(tmp_path)) == 1


def test_unknown_project_is_refused(tmp_path):
    with pytest.raises(ValueError):
        lg.read_invocations("vnx-dev", tmp_path, DAY, DAY, tmp_path)


def test_worktree_listing_failure_is_visible(tmp_path):
    issues = []
    assert REAL_CHECKOUT_ROOTS(tmp_path / "not-a-repo", issues) == [tmp_path / "not-a-repo"]
    assert issues and issues[0].startswith("source_missing")


def test_worktree_logs_are_read(tmp_path, monkeypatch):
    monkeypatch.setattr(lg, "checkout_roots", REAL_CHECKOUT_ROOTS)
    main, wt = tmp_path / "main", tmp_path / "wt"
    subprocess.run(["git", "init", "-q", str(main)], check=True)
    subprocess.run(["git", "-C", str(main), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                    "--allow-empty", "-m", "x"], check=True)
    subprocess.run(["git", "-C", str(main), "worktree", "add", "-q", str(wt)], check=True)
    mc_log(wt)
    assert run("mission-control", main)["records"] == 1


def good(**changes):
    inv = dict(key="k", repo="Vinix24/mission-control", pr=1, sha=SHA, start=datetime(2026, 12, 1, tzinfo=timezone.utc),
               source="s", conclusion="success", failed_tests=None, wall=None)
    return lg.make_local_record("mission-control", dict(inv, **changes), NOW)


def test_validate_accepts_local_record_only_with_the_local_gate():
    ci_runs.validate_record(good())
    record = good()
    del record["gate"]
    with pytest.raises(ValueError):
        ci_runs.validate_record(record)


@pytest.mark.parametrize("change", [
    {"run_id": ""}, {"run_id": 7}, {"run_id": None}, {"run_attempt": 1},
    {"run_attempt_unknown_reason": None}, {"run_attempt_unknown_reason": "source_missing"},
    {"gate": "gitlab"}, {"event": "push"}])
def test_validate_rejects_a_broken_local_envelope(change):
    with pytest.raises(ValueError):
        ci_runs.validate_record(dict(good(), **change))


def test_github_record_with_null_attempt_still_fails():
    github = dict(good(), gate="github", run_id=5)
    with pytest.raises(ValueError):
        ci_runs.validate_record(github)
    with pytest.raises(ValueError):
        ci_runs.validate_record(dict(good(), gate=None, run_id=5))


def test_collect_local_gate_runs_skips_github_projects(tmp_path):
    from daily_metrics.collect import collect_local_gate_runs
    assert collect_local_gate_runs("vnx-dev", NOW, tmp_path / "state") is None


def test_collect_local_gate_runs_failure_is_a_beacon(tmp_path, monkeypatch):
    from daily_metrics import collect
    from daily_metrics.sources import local_gate_runs

    def broken(*args, **kwargs):
        raise OSError("disk gone")

    monkeypatch.setattr(local_gate_runs, "write_local_runs", broken)
    result = collect.collect_local_gate_runs("mission-control", NOW, tmp_path / "state",
                                             github_result={"reason": None}, project_root=tmp_path)
    assert result["reason"] == "writer_failed" and "disk gone" in result["error"]
    beacon = json.loads((tmp_path / "health" / "ci_runs.json").read_text())
    assert beacon["status"] == "fail" and beacon["details"]["local_gate"]["reason"] == "writer_failed"


def test_collect_local_gate_runs_success_merges_both_results_into_the_beacon(tmp_path):
    from daily_metrics import collect
    result = collect.collect_local_gate_runs("mission-control", NOW, tmp_path / "state",
                                             github_result={"reason": None, "written": 0}, project_root=tmp_path)
    beacon = json.loads((tmp_path / "health" / "ci_runs.json").read_text())
    assert result["coverage"] == "complete" and beacon["status"] == "ok"
    assert beacon["details"]["written"] == 0 and beacon["details"]["local_gate"]["records"] == 0


def end_marker(root, text="gate-rc=0 einde 2026-12-01T10:12:25Z"):
    outer = root / "outer"
    outer.mkdir(exist_ok=True)
    (outer / "poort.log").write_text(f"start\n{MC_HEADER}\nGROEN\n{text}\n")
    return outer


def test_later_end_marker_adds_wall_seconds_across_two_runs(tmp_path):
    mc_log(tmp_path)
    assert run("mission-control", tmp_path)["written"] == 1
    assert stored(tmp_path)[-1]["wall_seconds"]["value"] is None
    second = run("mission-control", tmp_path, end_marker(tmp_path))
    assert second["written"] == 1
    assert stored(tmp_path)[-1]["wall_seconds"]["value"] == 745.0


def test_later_junit_file_adds_failed_tests_across_two_runs(tmp_path):
    seo_log(tmp_path, xml={"parallel": None})
    review(tmp_path)
    assert run("seocrawler-v2", tmp_path)["written"] == 1
    assert stored(tmp_path)[-1]["failed_tests"]["value"] is None
    folder = tmp_path / "claudedocs" / "local_ci_evidence"
    (junit,) = [p for p in folder.glob("*_serieel_junit.xml")]
    (folder / junit.name.replace("serieel", "parallel")).write_text(junit.read_text())
    assert run("seocrawler-v2", tmp_path)["written"] == 1
    assert stored(tmp_path)[-1]["failed_tests"]["value"] == ["tests/t.py::TestA::test_one"]


def test_identical_second_run_writes_nothing_after_evidence_grew(tmp_path):
    mc_log(tmp_path)
    outer = end_marker(tmp_path)
    assert run("mission-control", tmp_path, outer)["written"] == 1
    assert run("mission-control", tmp_path, outer)["written"] == 0
    assert len(stored(tmp_path)) == 1


def test_successor_that_loses_a_known_field_is_not_written(tmp_path):
    mc_log(tmp_path)
    outer = end_marker(tmp_path)
    assert run("mission-control", tmp_path, outer)["written"] == 1
    (outer / "poort.log").unlink()
    assert run("mission-control", tmp_path, outer)["written"] == 0
    rows = stored(tmp_path)
    assert len(rows) == 1 and rows[0]["wall_seconds"]["value"] == 745.0


def test_local_supersedes_needs_a_strict_superset_of_known_fields(tmp_path):
    mc_log(tmp_path)
    run("mission-control", tmp_path)
    old = stored(tmp_path)[0]
    new = json.loads(json.dumps(old))
    new["wall_seconds"] = dict(value=745.0, source="s", unknown_reason=None)
    assert ci_runs.supersedes(new, old) is True
    assert ci_runs.supersedes(old, new) is False
    assert ci_runs.supersedes(old, old) is False
    gone = json.loads(json.dumps(new))
    gone["conclusion"] = dict(value=None, source="s", unknown_reason="local_gate_unmapped")
    gone["failed_tests"] = dict(value=["x"], source="s", unknown_reason=None)
    assert ci_runs.supersedes(gone, new) is False
