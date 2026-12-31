"""ADR-124 LF-2: ``forge.py`` answers about a change, and the review chain asks it.
The rows of CALLERS also hold on the code before the move: no caller asks another question now.
"""
from __future__ import annotations

import ast
import contextlib
import importlib
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

import pytest

REAL_RUN = subprocess.run  # taken before a fixture of conftest.py answers for ``gh pr view``
SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
MOVED = ["gate_runner.py", "gate_reanchor_cli.py", *(f"lib/{name}.py" for name in (
    "governed_lane", "wiring_gate", "review_cap_tiebreaker", "gate_executor", "governance_enforcer", "gate_request_handler"))]
STAT = "additions,deletions,changedFiles,files"
CFG = NS(name="x", level=1)
DIFF = ["pr", "diff", "7"]
WAIT = {"timeout": 5}


@pytest.fixture
def gh(tmp_path, monkeypatch):
    """A stand-in on PATH: ``started`` is (folder, arguments) per start, ``limits`` is (timeout, check)."""
    monkeypatch.setattr("sys.path", [*sys.path, str(SCRIPTS)])
    log, stub = tmp_path / "gh.log", tmp_path / "gh"
    stub.write_text(f'#!/bin/sh\n{{ pwd -P; printf "%s\\n" "$@"; echo --; }} >> "{log}"\n'
                    'printf answer; echo reason >&2; exit 3\n', encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", str(stub.parent), prepend=":")
    monkeypatch.chdir(tmp_path)
    spy = mock.Mock(wraps=REAL_RUN)
    monkeypatch.setattr(subprocess, "run", spy)
    return NS(folder=str(tmp_path.resolve()), started=lambda: [
        (one.split("\n")[0], one.split("\n")[1:]) for one in log.read_text(encoding="utf-8").split("\n--\n")[:-1]],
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
    ("comment", (7, "two words"), {}, ["pr", "comment", "7", "--body", "two words"]),
]


@pytest.mark.parametrize("name,args,limit,argv", FUNCTIONS)
def test_a_question_starts_gh_once_and_hands_back_what_it_said(gh, name, args, limit, argv):
    assert (SCRIPTS / "lib" / "forge.py").is_file()
    answer = getattr(importlib.import_module("forge"), name)(*args, **limit)
    assert gh.started() == [(gh.folder, argv)]
    assert gh.limits() == [(limit.get("timeout"), False)]
    assert (answer.returncode, answer.stdout, answer.stderr) == (3, "answer", "reason\n")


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
    ("gate_request_handler", lambda m, t: m.GateRequestHandlerMixin._trigger_github_comment(
        None, 7, "hi"), ["pr", "comment", "7", "--body", "hi"], None, False),
]


@pytest.mark.parametrize("module,ask,argv,timeout,check", CALLERS)
def test_a_caller_asks_the_same_question_as_before_the_move(gh, tmp_path, module, ask, argv, timeout, check):
    loaded = importlib.import_module(module)
    with mock.patch("gate_request_handler.text_refusal", return_value=(None, "")), \
            contextlib.suppress(Exception):  # each caller reads exit 3 its own way; the start is the subject
        ask(loaded, tmp_path)
    assert gh.started() == [(gh.folder, argv)]
    assert gh.limits() == [(timeout, check)]


def test_gate_sh_reads_the_head_branch_and_hides_the_reason(gh):
    """Exit 3 with an answer counts as an answer: the line before the move ended in ``|| true`` too."""
    done = subprocess.run(["bash", "-c", f'VNX_HOME="{SCRIPTS.parent}"; . "{SCRIPTS}/commands/gate.sh"; '
                           "_g_pr_head_branch 7"], capture_output=True, text=True, timeout=60)
    assert (done.returncode, done.stdout, done.stderr) == (0, "answer", "")
    assert gh.started() == [(gh.folder, [*_view("headRefName"), "--jq", ".headRefName"])]


def test_no_moved_file_starts_gh_itself():
    found = [f"{name}:{node.lineno}" for name in MOVED
             for node in ast.walk(ast.parse((SCRIPTS / name).read_text(encoding="utf-8")))
             if isinstance(node, (ast.List, ast.Tuple)) and node.elts
             and isinstance(node.elts[0], ast.Constant) and node.elts[0].value == "gh"]
    shell = (SCRIPTS / "commands" / "gate.sh").read_text(encoding="utf-8")
    assert found + re.findall(r"(?m)(?:^|\$\(|[|;&])[ \t]*gh [^\n]*", shell) == []
