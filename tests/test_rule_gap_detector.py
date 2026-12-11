"""The rule-gap detector: recurring review patterns no instruction or role file carries."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "lib"))

import review_rounds  # noqa: E402
import rule_gap_detector as rgd  # noqa: E402

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
RECENT = "2026-12-09T10:00:00Z"
ROLE = "backend-developer"
TEXT = "The reader swallows the exception and reports an empty list."
KEY = ("NSF", "swallowed_exception")
RULE = "Keep a failure visible; never swallow it."


@pytest.fixture(autouse=True)
def _no_state_override(monkeypatch):
    monkeypatch.delenv("VNX_STATE_DIR", raising=False)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    _write(root / "agents" / ROLE / "CLAUDE.md", "Write tests.\n")
    _write(root / "scripts" / "lib" / "prompts" / "worker_footer.md", "Commit and stop.\n")
    return root


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _pr(store: Path, project: str, pr: int, *, instruction="Add a reader.", dispatch_id="",
        recorded_at=RECENT, role=ROLE, texts=(TEXT,), blocking_count=None, calibration=None, head="a"):
    """One failed gate round of a synthetic PR, with its result record and builder bundle."""
    dispatch_id = dispatch_id or f"build-{pr}"
    sha = head * 40
    gates = store / "state" / "review_gates"
    report = str(store / f"report-{pr}-{head}.md")
    row = {
        "project_id": project, "pr_number": pr, "head_sha": sha, "seat": "deepseek_gate",
        "reviewer": "deepseek_gate", "verdict": "fail",
        "blocking_count": len(texts) if blocking_count is None else blocking_count,
        "report_path": report, "dispatch_id": f"gate-{pr}", "branch": f"dispatch/{dispatch_id}",
        "source": "gate", **({"recorded_at": recorded_at} if recorded_at is not None else {}),
        **({"calibration": calibration} if calibration is not None else {}),
    }
    _write(gates / "results" / f"pr-{pr}-deepseek_gate.json", json.dumps({
        "commit_sha": sha, "report_path": report,
        "blocking_findings": [
            {"severity": "error", "message": text, "file_path": "scripts/x.py", "line": 3} for text in texts]}))
    with (gates / review_rounds.LEDGER_NAME).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")
    folder = store / "dispatches" / "completed" / dispatch_id
    _write(folder / "dispatch-spec.json", json.dumps({"role": role}))
    if instruction is not None:
        _write(folder / "instruction.md", instruction)


def _detect(repo, *stores):
    return rgd.detect_rule_gaps(stores, repo_root=repo, now=NOW)


@pytest.fixture
def store(tmp_path):
    return tmp_path / "store"


def _run(repo, store, **second):
    """PR 101 plus a PR 102 shaped by ``second``."""
    _pr(store, "vnx-dev", 101)
    _pr(store, "vnx-dev", 102, **second)
    return _detect(repo, ("vnx-dev", store))


def test_two_prs_with_the_same_pattern_give_one_gap(repo, store):
    result = _run(repo, store)
    (gap,) = result.gaps
    assert (gap.role, gap.cls, gap.mechanism) == (ROLE, *KEY)
    assert gap.prs == (("vnx-dev", 101), ("vnx-dev", 102))
    assert len(gap.finding_ids) == 2 and result.recurs_despite_rule == ()


def test_a_single_pr_gives_no_gap(repo, store):
    _pr(store, "vnx-dev", 101)
    assert _detect(repo, ("vnx-dev", store)).gaps == ()


def test_findings_heads_of_one_pr_count_once(repo, store):
    _pr(store, "vnx-dev", 101, texts=(TEXT, "A second path swallows the error."))
    _pr(store, "vnx-dev", 101, head="b", texts=("A third path swallows the error.",))
    assert _detect(repo, ("vnx-dev", store)).gaps == ()


@pytest.mark.parametrize("second_pr", [7, 101])
def test_fleet_wide_gap_carries_both_projects(repo, tmp_path, second_pr):
    _pr(tmp_path / "one", "vnx-dev", 101)
    _pr(tmp_path / "two", "example-b", second_pr)
    (gap,) = _detect(repo, ("vnx-dev", tmp_path / "one"), ("example-b", tmp_path / "two")).gaps
    assert gap.prs == (("example-b", second_pr), ("vnx-dev", 101))


@pytest.mark.parametrize("second", [
    {"blocking_count": 0},
    {"calibration": {"reask_result": "confirmed_advisory"}},
])
def test_an_excluded_round_is_no_second_pr(repo, store, second):
    assert _run(repo, store, **second).gaps == ()


def test_a_pr_whose_instruction_names_the_pattern_does_not_count(repo, store):
    result = _run(repo, store, instruction="Never SWALLOW\nan error.")
    assert result.gaps == () and result.counts["instruction_covered"] == 1


@pytest.mark.parametrize("instruction", [None, "", "  \n"])
def test_a_missing_or_empty_instruction_is_unverified(repo, store, instruction):
    result = _run(repo, store, instruction=instruction)
    assert result.gaps == () and result.counts["coverage_unverified"] == 1


def test_an_unreadable_or_escaping_instruction_is_unverified(repo, store, tmp_path):
    _pr(store, "vnx-dev", 101)
    _pr(store, "vnx-dev", 102, instruction=None)
    _pr(store, "vnx-dev", 103, instruction=None)
    bundles = store / "dispatches" / "completed"
    (bundles / "build-102" / "instruction.md").write_bytes(b"\xff\xfe\xfa")
    _write(tmp_path / "outside.md", "Add a reader.")
    (bundles / "build-103" / "instruction.md").symlink_to(tmp_path / "outside.md")
    result = _detect(repo, ("vnx-dev", store))
    assert result.gaps == () and result.counts["coverage_unverified"] == 2


@pytest.mark.parametrize("target", ["agents/backend-developer/CLAUDE.md", "scripts/lib/prompts/worker_footer.md"])
def test_a_rule_that_already_exists_is_recurs_despite_rule(repo, store, target):
    _write(repo / target, RULE)
    result = _run(repo, store)
    assert result.gaps == ()
    (recurring,) = result.recurs_despite_rule
    assert (recurring.role, recurring.mechanism) == (ROLE, KEY[1])
    assert recurring.prs == (("vnx-dev", 101), ("vnx-dev", 102))


def test_a_missing_role_file_gives_no_gap(repo, store):
    (repo / "agents" / ROLE / "CLAUDE.md").unlink()
    result = _run(repo, store)
    assert result.gaps == () and result.recurs_despite_rule == ()
    assert result.role_file_missing == (ROLE,) and result.counts["role_file_missing"] == 1


def test_a_role_that_is_a_path_reads_no_file(repo, store):
    _write(repo / "CLAUDE.md", "Write tests.")
    _pr(store, "vnx-dev", 101, role="..")
    _pr(store, "vnx-dev", 102, role="..")
    result = _detect(repo, ("vnx-dev", store))
    assert result.gaps == () and result.role_file_missing == ("..",)


def test_a_missing_footer_gives_no_gap(repo, store):
    (repo / "scripts" / "lib" / "prompts" / "worker_footer.md").unlink()
    result = _run(repo, store)
    assert result.gaps == () and result.counts["footer_unreadable"] == 1


@pytest.mark.parametrize("recorded_at", [None, "", "yesterday", "2026-12-09T10:00:00", "2026-11-12T12:00:00Z"])
def test_an_undated_or_29_day_old_finding_does_not_count(repo, store, recorded_at):
    result = _run(repo, store, recorded_at=recorded_at)
    assert result.gaps == ()
    # A row without a recorded_at at all may already be refused by the ledger reader.
    assert result.counts["stale_or_undated"] + result.counts["ledger_bad_line"] == 1


def test_the_window_edge_still_counts(repo, store):
    edge = (NOW - timedelta(days=rgd.WINDOW_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert len(_run(repo, store, recorded_at=edge).gaps) == 1


def test_a_planted_bugs_dispatch_is_skipped_and_counted(repo, store):
    result = _run(repo, store, dispatch_id="x-planted-bugs-1")
    assert result.gaps == () and result.counts["planted_bugs_skipped"] == 1


@pytest.mark.parametrize("broken", ["absent", "ledger_is_directory", "no_data_dir"])
def test_an_unreadable_store_is_reported_and_the_other_is_read(repo, store, tmp_path, broken):
    bad = tmp_path / "bad"
    if broken == "ledger_is_directory":
        (bad / "state" / "review_gates" / review_rounds.LEDGER_NAME).mkdir(parents=True)
    _pr(store, "vnx-dev", 101)
    _pr(store, "vnx-dev", 102)
    result = _detect(repo, ("example-b", None if broken == "no_data_dir" else bad), ("vnx-dev", store))
    assert len(result.gaps) == 1 and result.stores_read == 1
    assert result.project_unreadable == ("example-b",) and result.counts["project_unreadable"] == 1


def _cli(home: Path, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("VNX_")}
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "review_rule_gaps.py"), *args],
        env={**env, "HOME": str(home)}, capture_output=True, text=True, timeout=60)


def _home(tmp_path, *projects):
    home = tmp_path / "home"
    _write(home / ".vnx" / "projects.json",
           json.dumps({"projects": [{"name": p, "path": str(home / p), "project_id": p} for p in projects]}))
    return home


def _snapshot(root: Path):
    # The ledger reader's own lock file is the one file a read may leave behind.
    return {str(p): p.read_bytes() for p in root.rglob("*") if p.is_file() and not p.name.endswith(".lock")}


def test_shadow_prints_json_lines_writes_nothing_and_exits_0(tmp_path):
    home = _home(tmp_path, "vnx-dev", "example-b")
    recent = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    # A mechanism the real role file and footer of this checkout, which the CLI reads, do not carry.
    text = "The option terminator is not recognised by the guard."
    _pr(home / ".vnx-data" / "vnx-dev", "vnx-dev", 101, texts=(text,), recorded_at=recent)
    _pr(home / ".vnx-data" / "vnx-dev", "vnx-dev", 102, texts=(text,), recorded_at=recent)
    before = _snapshot(home)
    done = _cli(home, "--shadow")
    assert done.returncode == 0, done.stderr
    lines = [json.loads(line) for line in done.stdout.splitlines()]
    (gap,) = [line for line in lines if line["kind"] == "gap"]
    assert gap["mechanism"] == "command_form_not_matched" and len(gap["prs"]) == 2
    assert lines[-1]["kind"] == "counts" and lines[-1]["project_unreadable"] == 1
    assert _snapshot(home) == before


def test_shadow_with_zero_gaps_exits_0_and_project_selects(tmp_path):
    home = _home(tmp_path, "vnx-dev", "example-b")
    (home / ".vnx-data" / "vnx-dev").mkdir(parents=True)
    done = _cli(home, "--shadow", "--project", "vnx-dev")
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout.splitlines()[-1])["project_unreadable"] == 0


@pytest.mark.parametrize("projects,args", [
    ((), ()),
    (("vnx-dev",), ()),
    (("vnx-dev",), ("--project", "example-b")),
    (("vnx-dev",), ("--project", "../vnx-dev")),
])
def test_shadow_without_a_readable_store_exits_2(tmp_path, projects, args):
    home = _home(tmp_path, *projects)
    if args:
        (home / ".vnx-data" / "vnx-dev").mkdir(parents=True)
        (home / ".vnx-data" / "example-b").mkdir(parents=True)
    assert _cli(home, "--shadow", *args).returncode == 2


def test_without_shadow_it_refuses_with_64(tmp_path):
    done = _cli(_home(tmp_path, "vnx-dev"))
    assert done.returncode == 64 and done.stdout == "" and "--shadow" in done.stderr
