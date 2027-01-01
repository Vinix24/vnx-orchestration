#!/usr/bin/env python3
"""Tests for vnx_cli — pyproject.toml CLI skeleton (F44 PR-1)."""

import json
import sys
import subprocess
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

import pytest

# Ensure the repo root is on sys.path so vnx_cli is importable without install
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from vnx_cli.commands.dispatch_agent import vnx_dispatch_agent
from vnx_cli.commands.doctor import vnx_doctor, PASS, FAIL, WARN
from vnx_cli.commands.init_cmd import vnx_init
from vnx_cli.commands.status import vnx_status


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _doctor_args(project_dir, *, json_flag=False):
    return Namespace(project_dir=str(project_dir), json=json_flag)


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path_factory, monkeypatch):
    """`vnx init` and `vnx doctor` read the accounts under HOME: never the machine's."""
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("account_home")))


def _init_args(project_dir):
    return Namespace(project_dir=str(project_dir))


def _status_args(project_dir, *, json_flag=False):
    return Namespace(project_dir=str(project_dir), json=json_flag)


def _dispatch_agent_args(project_dir, agent, instruction, model="sonnet"):
    return Namespace(
        project_dir=str(project_dir),
        agent=agent,
        instruction=instruction,
        model=model,
    )


def _mock_launchd_agents_loaded(project_dir, monkeypatch):
    """Isolate doctor's launchd-agents check (golf C, C3) from tests whose
    actual concern is unrelated: report all required jobs as loaded for
    whatever project_id `vnx init` resolved. Without this, a worktree test
    run — where the OI-1117 guard always skips the real launchd install —
    would FAIL doctor for a reason the test isn't checking."""
    from vnx_cli import _engine as _launchd_engine

    launchd_engine_root = _launchd_engine.ensure_engine_on_path()
    launchd_dir = Path(launchd_engine_root) / "scripts" / "launchd"
    if str(launchd_dir) not in sys.path:
        sys.path.insert(0, str(launchd_dir))
    import launchd_project_scope as _lps

    project_id = _launchd_engine.read_marker_project_id(project_dir)
    monkeypatch.setattr(
        _lps,
        "_run_real_launchctl_list",
        lambda: (
            "PID\tStatus\tLabel\n"
            f"-\t0\tcom.vnx.gate-obligation-runner.{project_id}\n"
            f"-\t0\tcom.vnx.receipt-processor.{project_id}\n"
            f"-\t0\tcom.vnx.cleanup-reviewed-worktrees.{project_id}\n"
            f"-\t0\tcom.vnx.ledger-health.{project_id}\n"
            f"-\t0\tcom.vnx.daily-metrics.{project_id}\n"
        ),
    )


# ---------------------------------------------------------------------------
# main entry point
# ---------------------------------------------------------------------------

def test_main_entry_point(capsys):
    """vnx --help exits 0 and prints usage."""
    from vnx_cli.main import main

    with pytest.raises(SystemExit) as exc_info:
        with patch("sys.argv", ["vnx", "--help"]):
            main()

    assert exc_info.value.code == 0
    captured = capsys.readouterr()
    assert "vnx" in captured.out.lower() or "usage" in captured.out.lower()


# ---------------------------------------------------------------------------
# init
# ---------------------------------------------------------------------------

def test_init_creates_directories(tmp_path):
    """vnx init scaffolds .vnx/, agents/, .vnx-data/."""
    rc = vnx_init(_init_args(tmp_path))

    assert rc == 0
    assert (tmp_path / ".vnx").is_dir()
    assert (tmp_path / "agents").is_dir()
    assert (tmp_path / ".vnx-data").is_dir()


def test_init_writes_no_governance_profiles(tmp_path, capsys):
    """P8: vnx init writes no inert profile file; it prints how to select one."""
    vnx_init(_init_args(tmp_path))

    assert not (tmp_path / ".vnx" / "governance_profiles.yaml").exists()
    assert "VNX_GOVERNANCE_PROFILE" in capsys.readouterr().out


def test_init_creates_vnx_data_subdirs(tmp_path):
    """vnx init creates the project-local .vnx-data scaffold subdirs.

    receipts/ and logs/ now live under the resolved (external) state root, not
    project-local; the local scaffold is VNX_DATA_INIT_SUBDIRS.
    """
    vnx_init(_init_args(tmp_path))

    vnx_data = tmp_path / ".vnx-data"
    for subdir in ("state", "dispatches/pending", "dispatches/active",
                   "dispatches/completed", "events", "unified_reports"):
        assert (vnx_data / subdir).is_dir(), f"missing {subdir}"


def test_init_refuses_reinit_without_force(tmp_path):
    """A second vnx init refuses (rc=1) without --force and never clobbers files.

    init is no longer silently idempotent: once .vnx-version exists it requires
    --force to reinitialise, protecting an existing project from accidental
    overwrite. A governance profile file an operator already keeps is left
    untouched (P8: init neither writes, deletes nor rewrites one).
    """
    vnx_dir = tmp_path / ".vnx"
    vnx_dir.mkdir()
    profiles = vnx_dir / "governance_profiles.yaml"
    profiles.write_text("profiles:\n  default:\n    review_mode: full\n", encoding="utf-8")
    profiles_before = profiles.read_bytes()

    vnx_init(_init_args(tmp_path))
    rc = vnx_init(_init_args(tmp_path))

    assert rc == 1
    assert profiles.read_bytes() == profiles_before


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------

def test_doctor_detects_missing_dirs(tmp_path, capsys):
    """vnx doctor fails when .vnx/ and .vnx-data/ are missing."""
    rc = vnx_doctor(_doctor_args(tmp_path))

    assert rc == 1
    captured = capsys.readouterr()
    assert "FAIL" in captured.out


def test_doctor_passes_valid_project(tmp_path, capsys, monkeypatch):
    """vnx doctor passes with complete setup (after vnx init)."""
    # Home is isolated: ``release:main-drift`` reads this machine's
    # ~/.vnx-system/current, and a release that lags main belongs to the
    # machine, not to the validity of a freshly initialized project.
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    vnx_init(_init_args(tmp_path))

    # Add a dummy agent dir so the agents check is PASS not WARN
    (tmp_path / "agents" / "T1").mkdir(parents=True)

    _mock_launchd_agents_loaded(tmp_path, monkeypatch)
    _publish_git_repo(tmp_path)

    rc = vnx_doctor(_doctor_args(tmp_path))

    assert rc == 0
    captured = capsys.readouterr()
    assert "FAIL" not in captured.out


def _publish_git_repo(folder: Path, *, remote: bool = True) -> None:
    """A repository on ``main`` with one commit; with ``remote`` its origin/main resolves."""
    def git(*args):
        subprocess.run(["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                        "-c", "commit.gpgsign=false", *args], check=True, capture_output=True)
    git("init", "-q", "-b", "main")
    git("commit", "-q", "--allow-empty", "-m", "first")
    if remote:
        git("remote", "add", "origin", str(folder))
        git("update-ref", "refs/remotes/origin/main", "HEAD")


@pytest.mark.parametrize("state, status, detail", [
    ("plain", "WARN", "`vnx dispatch-agent` prints the commands"),
    ("no commit", "WARN", "has no commit"),
    ("no origin", "WARN", "git remote add origin"),
    ("published", "PASS", ""),
])
def test_doctor_project_git_row(tmp_path, capsys, state, status, detail):
    if state == "no commit":
        subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    elif state != "plain":
        _publish_git_repo(tmp_path, remote=state == "published")

    vnx_doctor(_doctor_args(tmp_path, json_flag=True))

    out = capsys.readouterr().out
    rows = {c["name"]: c for c in json.loads(out[out.index("{"):])["checks"]}
    assert rows["project:git"]["status"] == status
    assert (detail or str(tmp_path.resolve())) in rows["project:git"]["detail"]
    assert not ("git add" in out and "git push" in out)


def test_doctor_json_output(tmp_path):
    """vnx doctor --json returns valid JSON with expected structure."""
    vnx_init(_init_args(tmp_path))
    (tmp_path / "agents" / "T1").mkdir(parents=True)

    import io
    from contextlib import redirect_stdout

    buf = io.StringIO()
    with redirect_stdout(buf):
        vnx_doctor(_doctor_args(tmp_path, json_flag=True))

    data = json.loads(buf.getvalue())
    assert "checks" in data
    assert "project_dir" in data
    assert all("name" in c and "status" in c for c in data["checks"])


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------

def test_status_empty_project(tmp_path, capsys):
    """Status with no .vnx-data/ shows not initialized."""
    rc = vnx_status(_status_args(tmp_path))

    assert rc == 1
    captured = capsys.readouterr()
    assert "not initialized" in captured.out.lower() or "not initialized" in captured.err.lower()


def test_status_with_agents(tmp_path, capsys):
    """Status lists agents from agents/ dir.

    A subdir only counts as a resolvable agent when it has a CLAUDE.md —
    matching what dispatch_agent's resolver treats as a valid agent
    (list_available_agents / _resolve_agent_claude_md), not any bare dir.
    """
    vnx_init(_init_args(tmp_path))
    (tmp_path / "agents" / "T1").mkdir(parents=True)
    (tmp_path / "agents" / "T1" / "CLAUDE.md").write_text("# T1\n")
    (tmp_path / "agents" / "T2").mkdir(parents=True)
    (tmp_path / "agents" / "T2" / "CLAUDE.md").write_text("# T2\n")

    rc = vnx_status(_status_args(tmp_path))

    assert rc == 0
    captured = capsys.readouterr()
    assert "T1" in captured.out
    assert "T2" in captured.out


def test_status_json_output(tmp_path):
    """Status --json returns valid JSON with expected structure."""
    vnx_init(_init_args(tmp_path))
    (tmp_path / "agents" / "T1").mkdir(parents=True)
    (tmp_path / "agents" / "T1" / "CLAUDE.md").write_text("# T1\n")

    import io
    from contextlib import redirect_stdout

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = vnx_status(_status_args(tmp_path, json_flag=True))

    assert rc == 0
    data = json.loads(buf.getvalue())
    assert data["initialized"] is True
    assert "active_dispatches" in data
    assert "agents" in data
    assert "T1" in data["agents"]


def test_status_json_not_initialized(tmp_path):
    """Status --json with no .vnx-data/ returns JSON with initialized=False."""
    import io
    from contextlib import redirect_stdout

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = vnx_status(_status_args(tmp_path, json_flag=True))

    assert rc == 1
    data = json.loads(buf.getvalue())
    assert data["initialized"] is False


# ---------------------------------------------------------------------------
# dispatch-agent
# ---------------------------------------------------------------------------

def test_dispatch_agent_missing_agent(tmp_path, capsys):
    """Dispatch to non-existent agent fails with clear error."""
    rc = vnx_dispatch_agent(_dispatch_agent_args(tmp_path, "NonExistent", "do something"))

    assert rc == 1
    captured = capsys.readouterr()
    assert "NonExistent" in captured.err or "not found" in captured.err.lower()


def test_dispatch_agent_missing_claude_md(tmp_path, capsys):
    """Dispatch fails when agent dir exists but CLAUDE.md is missing."""
    (tmp_path / "agents" / "T9").mkdir(parents=True)
    # No CLAUDE.md created

    rc = vnx_dispatch_agent(_dispatch_agent_args(tmp_path, "T9", "do something"))

    assert rc == 1
    captured = capsys.readouterr()
    assert "T9" in captured.err
