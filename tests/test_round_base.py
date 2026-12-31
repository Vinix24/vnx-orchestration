"""OI-3575: a round on an existing PR starts on the head branch of that PR, never silently on main."""
import json, pytest
from unittest.mock import Mock, patch

from test_dispatch_agent_ref_flags import _build_dispatch_agent_parser, _make_agent, vnx_dispatch_agent  # sets sys.path
from test_lane_trusted_publication import DID, env, git, lp  # noqa: F401  (fixture)
from test_oi1906_envelope_work_ref_no_duplicate_pr import _AdapterResult, _enforce_push_pr  # its census entries
import dispatch_bridge, dispatch_worktree_isolation as dwi, headless_dispatch_daemon, stage_origin, vnx_cli._engine as _engine

HEAD, ON_HEAD, ROUND, READ_HEAD = f"dispatch/{DID}", f"origin/dispatch/{DID}", "dlv-round0001", stage_origin._pr_head_branch


@pytest.fixture(autouse=True)
def gh(monkeypatch):
    """GitHub knows PR 14, and PR 15 from a main; every other number is a failed read."""
    monkeypatch.setattr(stage_origin, "_pr_head_branch", head := Mock(
        side_effect=lambda number, root, **_: {14: HEAD, 15: "main"}.get(number) or (_ for _ in ()).throw(ValueError("gh rc=1"))))
    return head


@pytest.mark.parametrize("base_ref,work_ref,pr_id,expected,asked", [  # a third value in expected: the filled work_ref
    ("origin/main", HEAD, "14", ["origin/main"], []), ("origin/other", None, "99", ["origin/other"], [99]), (None, HEAD, None, [ON_HEAD], []),
    (None, ON_HEAD, "99", [ON_HEAD], []), (HEAD, None, "14", [HEAD, HEAD], [14]), ("", f"refs/heads/{HEAD}", "x", [ON_HEAD], []),
    (None, " ", " 14 ", [ON_HEAD, HEAD], [14]), (None, None, "15", ["origin/main"], [15]), (None, None, "plan-14", ["origin/main"], []),
    (None, None, None, ["origin/main"], []), ("origin/main", None, "14", ["origin/main"], [14]), (None, None, "99", None, [99]),
    (None, "origin/", "14", None, []),
])
def test_the_resolver_table(tmp_path, gh, capsys, base_ref, work_ref, pr_id, expected, asked):
    if expected is None:
        with pytest.raises(ValueError, match="gh rc=1" if asked else "names no branch"):
            _stage(tmp_path, work_ref=work_ref, pr_id=pr_id)
        assert not (tmp_path / "dispatches").exists()
    else:
        assert stage_origin.resolve_round_base(base_ref, work_ref, pr_id, tmp_path) == (expected[0], (expected + [work_ref])[1])
        assert capsys.readouterr().err.count(f"work_ref {HEAD}: this round is delivered on the branch of PR 14") == len(expected) - 1
    assert [call.args[0] for call in gh.call_args_list] == asked


def _stage(data_dir, **refs):
    return json.loads(dispatch_bridge.stage_spec_bundle(
        instruction_text="go", dispatch_id=ROUND, role="backend-developer", target_slot="T1", project_id="p1", data_dir=data_dir, **refs).read_text())


@pytest.mark.parametrize("given,parent", [({"parent_dispatch": "other"}, "other"), ({"origin_oi": "OI-1"}, "other"), ({}, DID)])
def test_a_filled_work_ref_refuses_no_given_parent(tmp_path, monkeypatch, given, parent):
    monkeypatch.setattr(stage_origin, "_read_oi_items", lambda _: {"items": [{"id": "OI-1", "origin_dispatch_id": "other"}]})
    spec = _stage(tmp_path, pr_id="14", **given)
    assert (spec["work_ref"], spec["parent_dispatch"]) == (HEAD, parent)


@pytest.mark.parametrize("flags,base,ref,warns", [
    (["--work-ref", HEAD], ON_HEAD, HEAD, 0), ([], ON_HEAD, HEAD, 0), (["--base-ref", "origin/main"], "origin/main", None, 1),
    (["--work-ref", HEAD, "--base-ref", "origin/main"], "origin/main", HEAD, 1),
])
def test_dispatch_agent_writes_the_round_base(git_ready, tmp_path, monkeypatch, capsys, flags, base, ref, warns):
    monkeypatch.setenv("VNX_DATA_DIR_EXPLICIT", "1"), monkeypatch.setenv("VNX_DATA_DIR", str(tmp_path / "d"))
    _make_agent(tmp_path, "backend-developer")
    args = _build_dispatch_agent_parser().parse_args(["dispatch-agent", "--agent", "backend-developer", "--project-dir", str(tmp_path), "--pr-id", "14", *flags])
    with patch.object(_engine, "engine_root", return_value=tmp_path), patch("dispatch_cli.run_dispatch", return_value=0):
        assert vnx_dispatch_agent(args) == 0
    spec, = (tmp_path / "d/dispatches/completed").glob("*/dispatch-spec.json")
    assert [json.loads(spec.read_text())[name] for name in ("base_ref", "work_ref")] == [base, ref]
    assert ["origin/main" in line and HEAD in line for line in capsys.readouterr().err.splitlines() if "without the changes of the PR" in line] == [True] * warns


def test_the_round_starts_on_the_branch_and_is_pushed_onto_it(env):  # noqa: F811
    head, _ = git(env["wt"], "rev-parse", "HEAD"), git(env["wt"], "push", "-q", "origin", HEAD)
    spec = _stage(env["tmp"] / "d", pr_id="14")
    wt = dwi.create_dispatch_worktree(ROUND, project_root=env["repo"], base_ref=spec["base_ref"])
    git(wt, "commit", "-q", "--allow-empty", "-m", "round")
    with patch("gh_pr_ensure.find_open_pr", return_value=14), patch("gh_pr_ensure.create_pr") as create:
        result = _enforce_push_pr(
            dispatch_id=ROUND, branch=f"dispatch/{ROUND}", wt_path=wt, repo_root=env["repo"], skip_pr=True, receipts_file=env["tmp"] / "r.ndjson",
            base_ref=spec["base_ref"], work_ref=spec["work_ref"], remote_url=lp.read_remote_url(env["repo"]), result=_AdapterResult(0, "", "success"))
    dwi._release_occupancy(wt)
    assert result.status == "success" and create.call_count == 0, result.error
    assert git(env["origin"], "rev-parse", f"{HEAD}~1") == head
    assert git(env["origin"], "for-each-ref", "--format=%(refname:short)").split() == [HEAD, "main"]


@pytest.mark.parametrize("state", ["MERGED", "CLOSED", None, "OPEN"])
def test_only_an_open_pr_makes_a_round(tmp_path, monkeypatch, state):
    monkeypatch.setattr(stage_origin, "_pr_head_branch", READ_HEAD)
    monkeypatch.setattr("pr_queue_state._run_gh", lambda *_: ({"headRefName": HEAD, **({"state": state} if state else {})}, None))
    if state != "OPEN":
        with pytest.raises(ValueError, match=f"PR 14 is {(state or 'unknown').lower()}: give --base-ref origin/main for new work"):
            _stage(tmp_path, pr_id="14")
        assert not (tmp_path / "dispatches").exists() and stage_origin._origin_from_pr(14, tmp_path) == DID
    spec = _stage(tmp_path, pr_id="14", **({} if state == "OPEN" else {"base_ref": "origin/main"}))
    assert (spec["base_ref"], spec["work_ref"]) == ((ON_HEAD, HEAD) if state == "OPEN" else ("origin/main", None))


def test_the_daemon_takes_a_round_only_from_the_header():
    assert [headless_dispatch_daemon._declared_base(text) for text in ("PR-ID: 14\ngo", "see PR #14")] == [None, "origin/main"]
