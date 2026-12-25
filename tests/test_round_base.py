"""OI-3575: a round on an existing PR starts on the head branch of that PR, never silently on main."""
import json
from unittest.mock import Mock, patch

import pytest

from test_dispatch_agent_ref_flags import _build_dispatch_agent_parser, _make_agent  # puts scripts/lib on sys.path
from test_lane_trusted_publication import DID, env, git  # noqa: F401  (fixture)
from test_oi1906_envelope_work_ref_no_duplicate_pr import _AdapterResult, _enforce_push_pr  # its census entries
import dispatch_bridge
import stage_origin

HEAD, ROUND = f"dispatch/{DID}", "dlv-round0001"


@pytest.fixture(autouse=True)
def gh(monkeypatch):
    """GitHub knows PR 14; every other number is a failed read."""
    head = Mock(side_effect=lambda number, root: HEAD if number == 14 else (_ for _ in ()).throw(ValueError("gh rc=1")))
    monkeypatch.setattr(stage_origin, "_pr_head_branch", head)
    return head


@pytest.mark.parametrize("base_ref,work_ref,pr_id,expected,asked", [
    ("origin/main", HEAD, "14", "origin/main", []), ("origin/other", None, "99", "origin/other", [99]),
    (None, HEAD, None, f"origin/{HEAD}", []), (None, f"origin/{HEAD}", "99", f"origin/{HEAD}", []),
    ("", f"refs/heads/{HEAD}", "x", f"origin/{HEAD}", []), (None, " ", " 14 ", f"origin/{HEAD}", [14]),
    (None, None, "plan-14", "origin/main", []), (None, None, None, "origin/main", []),
    (None, None, "99", None, [99]), (None, "origin/", "14", None, []),
])
def test_the_resolver_table(tmp_path, gh, base_ref, work_ref, pr_id, expected, asked):
    if expected is None:
        with pytest.raises(ValueError, match="gh rc=1" if asked else "names no branch"):
            _stage(tmp_path, work_ref=work_ref, pr_id=pr_id)
        assert not (tmp_path / "dispatches").exists()
    else:
        assert stage_origin.resolve_round_base(base_ref, work_ref, pr_id, tmp_path) == expected
    assert [call.args[0] for call in gh.call_args_list] == asked


def _stage(data_dir, **refs):
    return json.loads(dispatch_bridge.stage_spec_bundle(
        instruction_text="go", dispatch_id=ROUND, role="backend-developer", target_slot="T1", project_id="p1",
        data_dir=data_dir, **refs).read_text())


@pytest.mark.parametrize("flags,base,warns", [
    (["--work-ref", HEAD, "--pr-id", "14"], f"origin/{HEAD}", 0), (["--pr-id", "14"], f"origin/{HEAD}", 0),
    (["--work-ref", HEAD, "--pr-id", "14", "--base-ref", "origin/main"], "origin/main", 1),
])
def test_dispatch_agent_writes_the_round_base(tmp_path, monkeypatch, capsys, flags, base, warns):
    from vnx_cli import _engine
    from vnx_cli.commands.dispatch_agent import vnx_dispatch_agent
    monkeypatch.setenv("VNX_DATA_DIR_EXPLICIT", "1")
    monkeypatch.setenv("VNX_DATA_DIR", str(tmp_path / "d"))
    _make_agent(tmp_path, "backend-developer")
    args = _build_dispatch_agent_parser().parse_args(
        ["dispatch-agent", "--agent", "backend-developer", "--project-dir", str(tmp_path), *flags])
    with patch.object(_engine, "engine_root", return_value=tmp_path), patch("dispatch_cli.run_dispatch", return_value=0):
        assert vnx_dispatch_agent(args) == 0
    spec, = (tmp_path / "d/dispatches/completed").glob("*/dispatch-spec.json")
    assert json.loads(spec.read_text())["base_ref"] == base
    warned = [line for line in capsys.readouterr().err.splitlines() if "without the changes of the PR" in line]
    assert len(warned) == warns and all("origin/main" in line and HEAD in line for line in warned)


def test_the_round_starts_on_the_branch_and_is_pushed_onto_it(env):  # noqa: F811
    import dispatch_worktree_isolation as dwi
    from lane_publication import read_remote_url
    head = git(env["wt"], "rev-parse", "HEAD")
    git(env["wt"], "push", "-q", "origin", HEAD)
    spec = _stage(env["tmp"] / "d", work_ref=HEAD, pr_id="14")
    wt = dwi.create_dispatch_worktree(ROUND, project_root=env["repo"], base_ref=spec["base_ref"])
    assert git(wt, "rev-parse", "HEAD") == head
    git(wt, "commit", "-q", "--allow-empty", "-m", "round")
    with patch("gh_pr_ensure.find_open_pr", return_value=14), patch("gh_pr_ensure.create_pr") as create:
        result = _enforce_push_pr(
            dispatch_id=ROUND, branch=f"dispatch/{ROUND}", wt_path=wt, repo_root=env["repo"], skip_pr=True,
            receipts_file=env["tmp"] / "r.ndjson", base_ref=spec["base_ref"], work_ref=spec["work_ref"],
            remote_url=read_remote_url(env["repo"]), result=_AdapterResult(0, "", "success"))
    dwi._release_occupancy(wt)
    assert result.status == "success" and create.call_count == 0, result.error
    assert git(env["origin"], "rev-parse", f"{HEAD}~1") == head
    assert git(env["origin"], "for-each-ref", "--format=%(refname:short)").split() == [HEAD, "main"]


def test_the_daemon_takes_a_round_only_from_the_header():
    from headless_dispatch_daemon import _declared_base
    assert [_declared_base(text) for text in ("PR-ID: 14\ngo", "see PR #14")] == [None, "origin/main"]
