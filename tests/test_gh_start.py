"""One guarded start of ``gh`` (ADR-124, decision 5): with local mode on, nothing starts and each caller says why."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path[:0] = [str(SCRIPTS / d) for d in ("lib", "forge", "probes", "")]


@pytest.fixture
def local(monkeypatch):
    """Local mode on, and every start of a process recorded."""
    import gh_start

    started = []
    monkeypatch.setattr(gh_start, "local_mode", lambda: True)
    for name in ("run", "Popen"):
        monkeypatch.setattr(subprocess, name, lambda *a, **k: started.append(a))
    return started


def test_arguments_arrive_unchanged():
    import gh_start

    seen = []
    argv = ["gh", "pr", "view", "7"]
    assert gh_start.run(argv, runner=lambda *a, **k: seen.append((a, k)) or "done", cwd="x", timeout=3) == "done"
    assert seen == [((argv,), {"cwd": "x", "timeout": 3})]


def test_apply_branch_protection_refuses(local, tmp_path, capsys, monkeypatch):
    import apply_branch_protection as apply

    for call in (lambda: apply._put_protection(tmp_path, "main", {}),
                 lambda: apply._patch_required_signatures(tmp_path, "main", True),
                 lambda: apply._patch_repo_auto_merge(tmp_path, True),
                 lambda: apply._fetch_live(tmp_path, "main", "gh")):
        with pytest.raises(OSError, match="local_mode"):
            call()
    monkeypatch.setattr(apply, "ensure_project_is_not_the_install", lambda *a: None)
    (tmp_path / "p.yaml").write_text("x")
    assert apply.main(["--project-root", str(tmp_path), "--yaml-path", str(tmp_path / "p.yaml")]) == 1
    assert "local_mode" in capsys.readouterr().err and local == []


def test_library_callers_refuse(local, tmp_path, monkeypatch):
    import chain_origin_anchor as anchor
    import forge_check_run
    import review_scope
    import track_done_when

    status = anchor.check_branch_protection(tmp_path, owner_repo="o/r")
    assert status.confirmed is False and "local_mode" in status.reason
    monkeypatch.setattr(anchor, "_owner_repo_from_remote", lambda *a: None)  # a local origin names no repo
    assert anchor.check_branch_protection(tmp_path).reason == "local_mode"
    with pytest.raises(OSError, match="local_mode"):
        anchor._pr_url_for(tmp_path, 1)
    with pytest.raises(OSError, match="local_mode"):
        review_scope.main_ci_green(tmp_path)
    finding = track_done_when.run_command("gh pr list", None, tmp_path, "p", 5)
    assert finding["status"] == "fail" and "local_mode" in finding["detail"]
    with pytest.raises(forge_check_run.ForgeAPIError, match="local_mode"):
        forge_check_run._api_request("GET", "https://api.github.invalid/x", headers={})
    assert local == []


def test_probes_refuse(local, tmp_path):
    import builder_round2_probe
    import builder_sandbox_live

    verdict, why = builder_round2_probe._check_no_pr(tmp_path, "b")
    assert verdict == builder_round2_probe.UNMEASURED and "local_mode" in why
    assert builder_sandbox_live._call(subprocess.run, ["gh", "pr", "list"], {}, 5) == ("", "local_mode")
    assert local == []


@pytest.mark.parametrize("answer, said", [("True", "protect_branch.sh: local_mode"), ("1/0", "cannot be read")])
def test_protect_branch_refuses(tmp_path, answer, said):
    for folder in ("commands", "lib", "bin"):
        (tmp_path / folder).mkdir()
    shutil.copy(SCRIPTS / "commands" / "protect_branch.sh", tmp_path / "commands")
    (tmp_path / "lib" / "gh_start.py").write_text(f"def local_mode():\n    return {answer}\n")
    (tmp_path / "gh_start.py").write_text("def local_mode():\n    return False\n")  # in the folder of the caller: never run
    gh = tmp_path / "bin" / "gh"
    gh.write_text('#!/bin/sh\ntouch "$0.started"\n')
    gh.chmod(0o755)
    done = subprocess.run(["bash", str(tmp_path / "commands" / "protect_branch.sh"), "o/r"], capture_output=True,
                          text=True, cwd=tmp_path, env={**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"})
    assert done.returncode == 1 and said in done.stderr
    assert not (tmp_path / "bin" / "gh.started").exists()
