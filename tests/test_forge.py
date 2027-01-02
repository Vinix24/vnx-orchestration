"""ADR-124 LF-2 to LF-4: ``forge.py`` answers about a change; the review chain, the merge door and the runner ask it.
The rows of CALLERS also hold on the code before the move: no caller asks another question now.
"""
from __future__ import annotations

import ast
import contextlib
import importlib
import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

import pytest
from blast_radius_gate import gh as REAL_GH  # as REAL_RUN: conftest.py switches both off
from track_reconciler import _load_merged_prs_from_gh as REAL_MERGED

REAL_RUN = subprocess.run  # taken before a fixture of conftest.py answers for ``gh pr view``
SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
MOVED = ["gate_runner.py", "gate_reanchor_cli.py", *(f"lib/{name}.py" for name in (
    "governed_lane", "wiring_gate", "review_cap_tiebreaker", "gate_executor", "governance_enforcer")),
         "pr_merge.py", "pre_merge_gate.py", "closure_verifier.py", *(f"lib/{name}.py" for name in (
             "pr_readiness", "operator_queue_grant", "pr_queue_state", "forge_gate_publisher", "ci_contexts",
             "merge_preflight_ci_check", "main_window", "merge_preflight_adr_check", "file_scope_overlap", "merge_target",
             "forge_protection_drift")),
         "gate_obligation_runner.py", *(f"lib/{name}.py" for name in (
             "gate_recorder", "gate_request_handler", "report_to_receipt_converter", "phantom_guard", "gh_pr_ensure", "lane_inputs",
             "blast_radius_gate", "blast_radius_sources", "track_reconciler", "objective_reconcile", "operator_queue_ask", "branch_gc")),
         "cleanup_reviewed_worktrees.py"]
# What a moved file still says to ``gh`` itself: a runner without a question, and questions about something else.
KEPT = {"pr_merge.py": ["api", "api repos/{owner}/{repo}/commits/main", "gh"], "closure_verifier.py": ["gh"],
        "lib/pr_queue_state.py": ["gh"], "lib/ci_contexts.py": ["gh"], "lib/merge_preflight_ci_check.py": ["gh", "gh auth"],
        "lib/main_window.py": ["gh"] * 3, "lib/merge_preflight_adr_check.py": ["gh"] * 2, "lib/file_scope_overlap.py": ["gh"],
        "lib/merge_target.py": ["gh"], "lib/forge_protection_drift.py": ["gh"] * 6,
        "gate_obligation_runner.py": ["gh"], "lib/lane_inputs.py": ["gh"], "lib/blast_radius_gate.py": ["gh"],
        "cleanup_reviewed_worktrees.py": ["gh"]}
STAT = "additions,deletions,changedFiles,files"
CFG = NS(name="x", level=1)
DIFF = ["pr", "diff", "7"]
WAIT = {"timeout": 5}


@pytest.fixture
def gh(tmp_path, monkeypatch):
    """A stand-in on PATH: ``started`` is (folder, arguments) per start, ``limits`` is (timeout, check).
    GH_SAYS and GH_EXIT change its answer."""
    monkeypatch.setattr("sys.path", [str(SCRIPTS / "lib"), *sys.path, str(SCRIPTS)])  # lib first: both hold a daily_metrics
    log, stub = tmp_path / "gh.log", tmp_path / "gh"
    stub.write_text(f'#!/bin/sh\n{{ pwd -P; printf "%s\\n" "$@"; echo --; }} >> "{log}"\n'
                    'printf "%s" "${GH_SAYS-answer}"; echo reason >&2; exit ${GH_EXIT-3}\n', encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", str(stub.parent), prepend=":")
    monkeypatch.setenv("HOME", str(tmp_path))  # no list of private names of this machine: a comment is read against none
    monkeypatch.delenv("VNX_PRIVATE_NAMES_FILE", raising=False)
    monkeypatch.chdir(tmp_path)
    spy = mock.Mock(wraps=REAL_RUN)
    monkeypatch.setattr(subprocess, "run", spy)
    return NS(folder=str(tmp_path.resolve()), started=lambda: [
        (one.split("\n")[0], one.split("\n")[1:]) for one in log.read_text(encoding="utf-8").split("\n--\n")[:-1]],
        output=lambda: {(call.kwargs.get("capture_output"), call.kwargs.get("text"))
                        for call in spy.call_args_list if call.args[0][0] == "gh"},
        limits=lambda: [(call.kwargs.get("timeout"), bool(call.kwargs.get("check")))
                        for call in spy.call_args_list if call.args[0][0] == "gh"])


def _view(fields):
    return ["pr", "view", "7", "--json", fields]


FUNCTIONS = [
    ("base_and_head", (7, "headRefOid"), WAIT, _view("headRefOid")),
    ("files", (7, STAT), WAIT, _view(STAT)),
    ("diff", (7,), WAIT, DIFF),
    ("checks", (7, "name,state"), WAIT, ["pr", "checks", "7", "--json", "name,state"]),
    ("for_branch", ("a/b",), WAIT, ["pr", "list", "--head", "a/b", "--json", "number,state"]),
    ("head_branch", (7,), {}, [*_view("headRefName"), "--jq", ".headRefName"]),
]
AUTO = ["api", "repos/{owner}/{repo}", "--jq", ".allow_auto_merge"]
MERGE = ["pr", "merge", "7", "--squash", "--match-head-commit", "abc"]
IN_REPO = ["pr", "view", "7", "--repo", "o/r", "--json", "state"]
BRANCH = ["pr", "list", "--head", "a/b", "--state", "all", "--json"]
OPEN = ["pr", "list", "--state", "open", "--json", "number", "--limit", "50"]


def _api(path, *more):
    return ["api", f"repos/{{owner}}/{{repo}}{path}", *more]


CHECK_RUNS = _api("/commits/abc/check-runs?per_page=100&filter=all", "--paginate", "--slurp")
STATUSES, RUNS = _api("/commits/abc/status?per_page=100"), _api("/actions/runs?head_sha=abc&per_page=100")
JOBS, PROTECTION = _api("/actions/runs/9/jobs?per_page=100"), _api("/branches/dev/protection")
ON_COMMIT = ["run", "list", "--commit", "abc", "--workflow", "CI", "--limit", "10", "--json"]
ON_BRANCH = ["run", "list", "--branch", "a/b", "--workflow", "CI"]
COMMITS = _api("/commits?sha=dev&per_page=5", "--jq", ".[] | [.sha, .commit.committer.date] | @tsv")
COMMIT_FILES, COMMIT_AT = _api("/commits/abc", "--jq", ".files[].filename"), _api("/commits/a/b%23", "--jq", ".sha")
PR_FILES, AT_REF = _api("/pulls/7/files", "--paginate", "--slurp"), _api("/contents/docs/x?ref=a%2Fb")
MERGED = ["pr", "list", "--state", "merged", "--json"]
REPO_NAME = ["repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"]
QUEUE = ["api", "graphql", "-F", "owner={owner}", "-F", "name={repo}", "-f", "branch=dev", "-f"]
NEWEST = ["pr", "list", "--state", "all", "--head", "dispatch/d", "--json", "number", "--limit", "1"]
CLOSE, COMMENT = ["pr", "close", "7", "--repo", "o/r"], ["pr", "comment", "7", "--body"]
COMMIT, ONE_BRANCH = ["api", "repos/o/r/commits/abc"], ["api", "repos/o/r/branches/dispatch/d"]
REFS = ["api", "--paginate", "--slurp", "repos/o/r/git/matching-refs/heads/dispatch/"]
ALL_OF, IN_ORDER = ["--state", "all", "--head", "a/b", "--json"], ["pr", "list", "--state", "open", "--limit", "200", "--json"]
OPEN_OF, STATE_OF = ["api", "-i", "repos/{owner}/{repo}/pulls?state=open&head={owner}%3Aa%2Fb%23"], [*_view("state"), "--jq", ".state"]
WITH_COMMIT = ["api", "repos/o/r/commits/abc/pulls?per_page=100"]
CREATE = ["pr", "create", "--title", "one", "--body", "two", "--head", "a/b"]
FAILED, LOG = ["run", "list", "--branch", "a/b", "--status", "failure", "--limit", "10", "--json"], ["run", "view", "9", "--log-failed"]
DOOR = [
    ("all_of_branch", ("a/b", "url"), {}, ["pr", "list", *ALL_OF, "url"]),
    ("all_of_branch", ("a/b", "url"), {"repo": "o/r"}, ["pr", "list", "--repo", "o/r", *ALL_OF, "url"]),
    ("all_of_branch", ("a/b", "url"), {"repo": ""}, ["pr", "list", "--repo", "", *ALL_OF, "url"]),
    ("first_in_state", ("open", "200", "url"), {}, [*IN_ORDER, "url"]), ("state_of", (7,), {}, STATE_OF),
    ("open_of_branch", ("a/b#",), {}, OPEN_OF), ("changes_with_commit", ("abc",), {"repo": "o/r"}, WITH_COMMIT),
    ("open_change", ("a/b",), {"title": "one", "body": "two", "draft": False}, CREATE),
    ("open_change", ("a/b",), {"title": "one", "body": "two", "draft": True}, [*CREATE, "--draft"]),
    ("failed_runs", ("a/b", "10", "url"), {}, [*FAILED, "url"]), ("failed_log", ("9",), {}, LOG),
    ("newest_of_branch", ("dispatch/d", "number", "1"), {}, NEWEST),
    ("comment_on_change", (7, "look"), {}, [*COMMENT, "look"]),
    ("close_change", (7, "back"), {"repo": "o/r"}, [*CLOSE, "--comment", "back"]),
    ("close_change", (7, ""), {"repo": "o/r"}, CLOSE),
    ("commit", ("abc",), {"repo": "o/r"}, COMMIT), ("branch", ("dispatch/d",), {"repo": "o/r"}, ONE_BRANCH),
    ("branches_under", ("dispatch/",), {"repo": "o/r"}, REFS),
    ("check_runs", ("abc", "all"), {}, CHECK_RUNS), ("commit_statuses", ("abc",), {}, STATUSES),
    ("workflow_runs", ("abc",), {}, RUNS), ("run_jobs", (9,), {}, JOBS), ("branch_protection", ("dev",), {}, PROTECTION),
    ("runs_on_commit", ("abc", "CI", "10", "url"), {}, [*ON_COMMIT, "url"]),
    ("runs_on_branch", ("a/b", "CI", "3", "url"), {}, [*ON_BRANCH, "--limit", "3", "--json", "url"]),
    ("runs_on_branch", ("a/b", "CI", "3", "url"), {"event": "push"},
        [*ON_BRANCH, "--event", "push", "--limit", "3", "--json", "url"]),
    ("commits", ("dev", 5), {}, COMMITS), ("commit_files", ("abc",), {}, COMMIT_FILES),
    ("commit_at", ("a/b#",), {}, COMMIT_AT), ("contents_at", ("docs/x", "a/b"), {}, AT_REF),
    ("files_with_status", (7,), {}, PR_FILES), ("repository_name", (), {}, REPO_NAME), ("repository", (), {}, _api("")),
    ("rulesets", (), {}, _api("/rulesets")), ("merge_queue", ("dev", "q"), {}, [*QUEUE, "query=q"]),
    ("change", (7, "state"), {}, _view("state")),
    ("change", (7, "state"), {"repo": "o/r"}, IN_REPO),
    ("change", (7, "state"), {"repo": ""}, ["pr", "view", "7", "--repo", "", "--json", "state"]),
    ("of_branch", ("a/b", "url"), {}, [*BRANCH, "url"]),
    ("in_state", ("open", "number", "50"), {}, OPEN),
    ("in_state", ("merged", "url", "3"), {}, ["pr", "list", "--state", "merged", "--json", "url", "--limit", "3"]),
    ("auto_merge_allowed", (), {}, AUTO),
    ("merge", (7, "squash"), {"head": "abc", "auto": False}, MERGE),
    ("merge", (7, "squash"), {"head": "abc", "auto": True}, [*MERGE, "--auto"]),
    ("merge", (7, "rebase"), {"head": "", "auto": False}, ["pr", "merge", "7", "--rebase"]),
]


@pytest.mark.parametrize("name,args,limit,argv", FUNCTIONS)
def test_a_question_starts_gh_once_and_hands_back_what_it_said(gh, name, args, limit, argv):
    assert (SCRIPTS / "lib" / "forge.py").is_file()
    answer = getattr(importlib.import_module("forge"), name)(*args, **limit)
    assert gh.started() == [(gh.folder, argv)]
    assert gh.limits() == [(limit.get("timeout"), False)]
    assert (answer.returncode, answer.stdout, answer.stderr) == (3, "answer", "reason\n")


@pytest.mark.parametrize("name,args,named,argv", DOOR)
def test_a_question_of_the_door_goes_through_gh_or_the_runner_of_the_caller(gh, tmp_path, name, args, named, argv):
    ask = getattr(importlib.import_module("forge"), name, None)
    assert ask is not None
    (tmp_path / "there").mkdir()
    answer = ask(*args, **named, cwd="there", timeout=5)
    assert (answer.returncode, answer.stdout, answer.stderr) == (3, "answer", "reason\n")
    assert (gh.started(), gh.limits()) == ([(f"{gh.folder}/there", argv)], [(5, False)])
    runner = mock.Mock()
    assert ask(*args, **named, run=runner) is runner.return_value
    assert runner.call_args_list == [mock.call(argv)]
    ask(*args, **named, run=runner, timeout=9)  # a limit is never dropped without a word
    assert runner.call_args == mock.call(argv, timeout=9)
    assert len(gh.started()) == 1


def _reanchor(m, tmp_path):
    with mock.patch.multiple(m, load_existing_result=lambda *a: {}, ensure_env=lambda: {"VNX_STATE_DIR": tmp_path}):
        m.main(["--pr", "7", "--gate", "glm_gate"])


CALLERS = [
    ("gate_runner", lambda m, t: m._pr_base_and_head(7), _view("baseRefName,headRefOid"), 300, False),
    ("gate_runner", lambda m, t: m.GateRunner._fetch_gh_pr_diff(7), DIFF, 60, False),
    ("gate_reanchor_cli", lambda m, t: m.current_contract_hash("glm_gate", 7), DIFF, 30, False),
    ("gate_reanchor_cli", _reanchor, _view("headRefOid,headRefName,files"), 30, False),
    ("governed_lane", lambda m, t: m.get_diff("7", None), DIFF, 60, False),
    ("wiring_gate", lambda m, t: m._get_pr_diff(7), DIFF, 30, True),
    ("review_cap_tiebreaker", lambda m, t: m.pr_diff_stat(7), _view(STAT), 60, False),
    ("gate_executor", lambda m, t: m.GateExecutorMixin._execute_ci_gate(NS(requests_dir=t, results_dir=t, state_dir=t),
        gate="ci_gate", pr_number=7, pr_id="", request_payload={}), ["pr", "checks", "7", "--json", "name,bucket,state"], 60, False),
    ("governance_enforcer", lambda m, t: m._resolve_pr_head_sha(7, {}), _view("headRefOid"), 30, False),
    ("governance_enforcer", lambda m, t: m.GovernanceEnforcer._check_ci_green_required(
        None, CFG, {"pr_number": 7}), ["pr", "checks", "7", "--json", "name,state,status"], 30, False),
    ("governance_enforcer", lambda m, t: m.GovernanceEnforcer._check_pr_must_exist_before_next_dispatch(
        None, CFG, {"branch": "a/b"}), ["pr", "list", "--head", "a/b", "--json", "number,state"], 20, False),
    ("blast_radius_sources", lambda m, t: m._read_files(REAL_GH, t, 7), _view("files,headRefOid,headRefName"), 30, True),
    ("blast_radius_sources", lambda m, t: m.open_pr_subjects(t, "p", t / "cache", REAL_GH),
        [*IN_ORDER, "number,headRefName,headRefOid"], 30, True),
]


@pytest.mark.parametrize("module,ask,argv,timeout,check", CALLERS)
def test_a_caller_asks_the_same_question_as_before_the_move(gh, tmp_path, module, ask, argv, timeout, check):
    loaded = importlib.import_module(module)
    with contextlib.suppress(Exception):  # each caller reads exit 3 its own way; the start is the subject
        ask(loaded, tmp_path)
    assert gh.started() == [(gh.folder, argv)]
    assert gh.limits() == [(timeout, check)]


PR_FIELDS = "number,title,state,headRefName,baseRefName,headRefOid,mergedAt,mergeCommit"
FACTS = "number,state,isDraft,title,headRefName,headRefOid,baseRefName,mergeable,mergeStateStatus"
BRANCH_FIELDS = "number,url,state,mergeStateStatus,mergeCommit,statusCheckRollup,headRefName,baseRefName"
BUDGET = NS(run=lambda call, args, label: (call(args, timeout=9), ""))
RUN_FIELDS = "conclusion,headSha,status,databaseId"
QUEUE_QUERY = ("query=query($owner:String!,$name:String!,$branch:String!)"
               "{repository(owner:$owner,name:$name){mergeQueue(branch:$branch){id}}}")
NAMED_GH = [  # (module, timeout, question, argument lists); the caller can name another program than ``gh``
    ("objective_reconcile", 15, lambda m, t, gh="gh": m._gh_pr_view(7, t, gh_binary=gh), _view("state,mergedAt")),
    ("merge_preflight_ci_check", 15, lambda m, t, gh="gh": m._query_commit_runs(t, gh, "abc", "CI"),
        [*ON_COMMIT, RUN_FIELDS + ",createdAt"]),
    ("main_window", 15, lambda m, t, gh="gh": m._read_commits(m._subprocess_runner, t, gh, "dev", 5), COMMITS),
    ("main_window", 15, lambda m, t, gh="gh": m.make_profile_reader(m._subprocess_runner, t, gh)("abc"), COMMIT_FILES),
    ("main_window", 15, lambda m, t, gh="gh": m._read_runs(m._subprocess_runner, t, gh, "a/b", "CI", 5), [*ON_BRANCH,
        "--event", "push", "--limit", "25", "--json", "databaseId,headSha,status,conclusion,createdAt,attempt"]),
    ("merge_preflight_adr_check", 20, lambda m, t, gh="gh": m.get_pr_added_adr_files(7, gh_bin=gh, project_root=t), PR_FILES),
    ("merge_preflight_adr_check", 20, lambda m, t, gh="gh": m.get_main_adr_numbers(
        gh_bin=gh, project_root=t, base_ref="a/b"), _api("/contents/docs/governance/decisions?ref=a%2Fb")),
    ("merge_target", 15, lambda m, t, gh="gh": m.resolve_target_repo(t, gh_bin=gh), REPO_NAME),
    ("forge_protection_drift", 20, lambda m, t, gh="gh": m._fetch_rest_protection(t, branch="dev", gh_bin=gh),
        PROTECTION, _api(""), _api("/rulesets")),
    ("forge_protection_drift", 20, lambda m, t, gh="gh": m.fetch_merge_queue(t, branch="dev", gh_bin=gh), [*QUEUE, QUEUE_QUERY]),
    ("forge_protection_drift", 20, lambda m, t, gh="gh": m.fetch_yaml_from_ref(t, "a/b", "docs/x", gh_bin=gh), AT_REF),
    ("forge_protection_drift", 8, lambda m, t, gh="gh": m._confirm_ref_exists(t, "a/b#", gh_bin=gh, timeout=8), COMMIT_AT),
]


def _asked_state(m, folder):
    with mock.patch.object(m, "project_checkout_path", lambda _project: folder):
        m.gh_pr_state("p", 7)


CHECKS = [*NAMED_GH,
    ("gh_pr_ensure", 20, lambda m, t: m.find_open_pr("a/b#", t), OPEN_OF),
    ("gh_pr_ensure", 60, lambda m, t: m.create_pr("a/b", t, title="one", body="two"), CREATE),
    ("gh_pr_ensure", 60, lambda m, t: m.create_pr("a/b", t, title="one", body="two", draft=True), [*CREATE, "--draft"]),
    ("track_reconciler", 30, lambda m, t: REAL_MERGED(t, cwd=str(t)),
        ["pr", "list", "--state", "merged", "--limit", "500", "--json", "number"]),
    ("operator_queue_ask", 20, _asked_state, STATE_OF),
    ("branch_gc", 30, lambda m, t: m.GhClient(t)("a/b"), ["pr", "list", *ALL_OF, "number,state,headRefOid"]),
    ("ci_contexts", 20, lambda m, t: m.fetch_required_checks(t, "dev"), PROTECTION),
    ("ci_contexts", 20, lambda m, t: m.fetch_check_runs(t, "abc", attempts="all"), CHECK_RUNS),
    ("ci_contexts", 20, lambda m, t: m.fetch_commit_statuses(t, "abc"), STATUSES),
    ("ci_contexts", 20, lambda m, t: m.fetch_workflow_runs(t, "abc"), RUNS),
    ("ci_contexts", 20, lambda m, t: m.fetch_run_jobs(t, 9), JOBS),
    ("pre_merge_gate", 15, lambda m, t: m._query_ci_runs(t, "a/b", "CI"), [*ON_BRANCH, "--limit", "10", "--json", RUN_FIELDS]),
    ("file_scope_overlap", 30, lambda m, t: m._fetch_merged_pr_branches(t), [*MERGED, "headRefName", "--limit", "5000"])]


def _configured_comment(m, _folder):
    with mock.patch.dict(os.environ, {"VNX_CLAUDE_GITHUB_REVIEW_TRIGGER": "1", "VNX_CLAUDE_GITHUB_REVIEW_COMMENT": "look"}):
        m.GateRequestHandlerMixin._apply_claude_github_configured_state(None, {}, 7)


SNAPSHOT = ["pr", "list", "--state", "all", "--json", "number,state,headRefName,headRefOid,isDraft", "--limit", "3000"]
OPEN_HEADS = ["pr", "list", "--state", "open", "--json", "number,headRefName", "--limit", "200"]
RUNNER_ASKS = [  # each takes a repository, and leaves ``--repo`` out for an empty name
    (lambda m, repo: m._GithubSnapshot(repo).prs(), SNAPSHOT), (lambda m, repo: m._pr_from_github("d", repo), NEWEST),
    (lambda m, repo: m._branch_from_github(7, repo), _view("headRefName")),
    (lambda m, repo: m._pr_state_from_github(7, repo), _view("state")), (lambda m, repo: m._list_open_prs(repo), OPEN_HEADS)]
SWEEP = [*ALL_OF, "number,state,mergedAt,headRefOid"]
RUNNER_CALLERS = [  # (module, timeout, question, argument lists)
    *(("cleanup_reviewed_worktrees", 30, lambda m, t, repo=repo: m.run_gh_pr_list(repo, "a/b"),
       ["pr", "list", "--repo", repo, *SWEEP]) for repo in ("o/r", "")),  # it never left ``--repo`` out
    ("cleanup_reviewed_worktrees", 30, lambda m, t: m.run_gh_commit_pulls("o/r", "abc"), WITH_COMMIT),
    *(("gate_obligation_runner", 20, lambda m, t, ask=ask, repo=repo: ask(m, repo), [*named, *argv])
      for ask, argv in RUNNER_ASKS for repo, named in (("o/r", ["--repo", "o/r"]), ("", []))),
    ("gate_obligation_runner", 20, lambda m, t: m._GithubSnapshot("o/r").commit_date("abc"), COMMIT),
    ("gate_obligation_runner", 20, lambda m, t: m._GithubSnapshot("o/r").branch_refs(), REFS),
    ("gate_obligation_runner", 20, lambda m, t: m._branch_exists_on_github("d", "o/r"), ONE_BRANCH),
    ("gate_recorder", 10, lambda m, t: m._gh_pr_view_json(7, "state", "o/r"), IN_REPO),
    ("gate_recorder", 10, lambda m, t: m._gh_pr_view_json(7, "state", "", 2), _view("state"), _view("state")),
    ("gate_recorder", 60, lambda m, t: m.close_pr(7, "back", repo="o/r"), [*CLOSE, "--comment", "back"]),
    ("gate_recorder", 60, lambda m, t: m.close_pr(7, "", repo="o/r"), CLOSE),
    ("gate_request_handler", None, lambda m, t: m.GateRequestHandlerMixin._trigger_github_comment(None, 7, "look"),
        [*COMMENT, "look"]),
    ("gate_request_handler", None, _configured_comment, [*COMMENT, "look"]),
    ("report_to_receipt_converter", 15, lambda m, t: m._verify_pr_exists(7), _view("state,headRefName"))]
# (module, question, what gh says with exit 0 or None for a failure, argument lists, timeout, folder of the caller)


def _red_runs(_forge, folder):
    """``lane_inputs`` from its file: conftest.py puts a stand-in under that name."""
    spec = importlib.util.spec_from_file_location("lane_inputs_itself", SCRIPTS / "lib" / "lane_inputs.py")
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    loaded._ci_failure(folder, "a/b")


RED_RUN = '[{"databaseId": 9, "headSha": "abc", "workflowName": "CI"}]'
DOOR_CALLERS = [
    ("forge", _red_runs, RED_RUN, [[*FAILED, "databaseId,headSha,workflowName"], LOG], 120, "there"),
    *((module, ask, "{}", argvs, timeout, "there") for module, timeout, ask, *argvs in CHECKS),
    *((module, ask, None, argvs, timeout, "") for module, timeout, ask, *argvs in RUNNER_CALLERS),
    ("phantom_guard", lambda m, t: m.resolve_pr_head_branch("7", repo=t), None, [_view("headRefName")], 10, "there"),
    ("pr_merge", lambda m, t: m._query_pr(7), None, [_view(PR_FIELDS)], 30, "there"),
    ("pr_merge", lambda m, t: m._do_merge(7, "squash", "abc"), None, [AUTO, MERGE], 30, "there"),
    ("pr_merge", lambda m, t: m._do_merge(7, "squash", "abc"), "false", [AUTO, MERGE, _view(PR_FIELDS)], 30, "there"),
    ("pr_merge", lambda m, t: m._do_merge(7, "squash", "abc"), "true",
        [AUTO, [*MERGE, "--auto"], _view(PR_FIELDS)], 30, "there"),
    ("pr_merge", lambda m, t: m._read_merge_commit(7, m._gh, BUDGET), None, [_view("mergeCommit")], 9, "there"),
    ("pr_merge", lambda m, t: m._merge_outcome_after_failure(7), None, [_view("state,autoMergeRequest")], 30, "there"),
    ("pr_readiness", lambda m, t: m.fetch_pr_facts(7, t), None, [_view(FACTS)], 20, "there"),
    ("operator_queue_grant", lambda m, t: m.pr_head(t, 7), None, [_view("headRefOid,baseRefName,state")], 20, "there"),
    ("pre_merge_gate", lambda m, t: m.resolve_pr_ref("7", t), None, [_view("headRefName,headRefOid")], 15, "there"),
    ("closure_verifier", lambda m, t: m._find_branch_pr("a/b"), None, [[*BRANCH, BRANCH_FIELDS]], 20, ""),
    ("pr_queue_state", lambda m, t: m._list_prs(t, "open", "number", "50"), None, [OPEN], 15, "there"),
    ("forge_gate_publisher", lambda m, t: m._gh_pr_json(7, "state", "o/r"), None, [IN_REPO], 15, ""),
]


@pytest.mark.parametrize("module,ask,says,argvs,timeout,folder", DOOR_CALLERS)
def test_the_door_asks_the_same_question_as_before_the_move(
        gh, tmp_path, monkeypatch, module, ask, says, argvs, timeout, folder):
    loaded, there = importlib.import_module(module), tmp_path / "there"
    there.mkdir()
    if module == "pr_merge":
        monkeypatch.setattr(loaded, "ENGINE_ROOT", there)
    if says is not None:
        monkeypatch.setenv("GH_SAYS", says), monkeypatch.setenv("GH_EXIT", "0")
    with contextlib.suppress(Exception):  # as above: the start is the subject
        ask(loaded, there)
    assert gh.started() == [(str(Path(gh.folder, folder)), argv) for argv in argvs]
    assert (gh.limits(), gh.output()) == ([(timeout, False)] * len(argvs), {(True, True)})


@pytest.mark.parametrize("module,ask", [(row[0], row[2]) for row in NAMED_GH])
def test_a_check_starts_the_program_that_its_caller_names(gh, tmp_path, monkeypatch, module, ask):
    loaded, start = importlib.import_module(module), mock.Mock(return_value=NS(returncode=0, stdout="{}", stderr=""))
    monkeypatch.setattr(subprocess, "run", start)
    with contextlib.suppress(Exception):  # as above: the start is the subject
        ask(loaded, tmp_path, "other-gh")
    assert {call.args[0][0] for call in start.call_args_list} == {"other-gh"}


def test_a_pull_request_is_not_closed_without_the_name_of_its_repository(gh, tmp_path):
    assert importlib.import_module("gate_recorder").close_pr(7, "back", repo="")[0] is False
    assert not (tmp_path / "gh.log").exists()


def test_the_door_checks_its_own_copy_of_forge(gh):
    """The door merges through ``forge.py``, so a changed copy of it has to refuse the merge as well."""
    assert "scripts/lib/forge.py" in importlib.import_module("pr_merge")._DOOR_INTEGRITY_PATHS


def test_the_command_passes_on_the_exit_code_and_the_reason_of_gh(gh):
    done = subprocess.run([sys.executable, str(SCRIPTS / "lib" / "forge.py"), "head-branch", "7"],
                          capture_output=True, text=True, timeout=60)
    assert (done.returncode, done.stdout, done.stderr) == (3, "answer", "reason\n")


def test_reanchor_raises_when_gh_fails_with_an_output_that_looks_like_a_diff(gh, monkeypatch):
    monkeypatch.setenv("GH_SAYS", "diff --git a/x b/x")
    with pytest.raises(RuntimeError, match="gh pr diff 7 failed: reason"):
        importlib.import_module("gate_reanchor_cli").current_contract_hash("glm_gate", 7)


def test_gate_sh_reads_the_head_branch_and_hides_the_reason(gh):
    """Exit 3 with an answer counts as an answer: the line before the move ended in ``|| true`` too."""
    done = subprocess.run(["bash", "-c", f'VNX_HOME="{SCRIPTS.parent}"; . "{SCRIPTS}/commands/gate.sh"; '
                           "_g_pr_head_branch 7"], capture_output=True, text=True, timeout=60)
    assert (done.returncode, done.stdout, done.stderr) == (0, "answer", "")
    assert gh.started() == [(gh.folder, [*_view("headRefName"), "--jq", ".headRefName"])]


def _said_to_gh(name):
    """The first words of each list for ``gh``, and each ``"pr", "<word>"`` among the arguments of a call."""
    for node in ast.walk(ast.parse((SCRIPTS / name).read_text(encoding="utf-8"))):
        items = node.elts if isinstance(node, (ast.List, ast.Tuple)) else node.args if isinstance(node, ast.Call) else []
        words = [item.value if isinstance(item, ast.Constant) else "gh" if getattr(item, "id", "") == "gh_bin" else None
                 for item in items]
        if "pr" in words[:-1] and isinstance(words[words.index("pr") + 1], str):
            yield " ".join(words[words.index("pr"):][:2])
        elif not isinstance(node, ast.Call) and words[:1] in (["gh"], ["api"], ["pr"]):
            yield " ".join(word for word in words[:2] if isinstance(word, str))


def test_no_moved_file_starts_gh_itself():
    assert {name: said for name in MOVED if (said := sorted(_said_to_gh(name)))} == KEPT
    shell = (SCRIPTS / "commands" / "gate.sh").read_text(encoding="utf-8")
    assert re.findall(r"(?m)(?:^|\$\(|[|;&])[ \t]*gh [^\n]*", shell) == []
