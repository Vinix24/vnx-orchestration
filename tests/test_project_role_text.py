"""The role text of a project reaches its builder, behind a switch (OI-3690, part a)."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))

import config_runtime
import dispatch_worktree_isolation
import skill_context
from fail_closed_evidence import FailClosedBlockError
from role_application import verify_role_applied

HEAD = "## Project rules for this role"
MARK = "Never touch the billing tables of this shop."
KEY = "VNX_PROJECT_ROLE_TEXT"


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.setattr(dispatch_worktree_isolation, "resolve_consumer_project_root", lambda: root)
    monkeypatch.setattr(config_runtime, "autowire", lambda *a, **k: True)
    monkeypatch.setattr(config_runtime, "strict_resolver", lambda: (lambda pid, key: None, "p"))
    monkeypatch.setattr("subprocess_dispatch._build_intelligence_section", lambda *a, **k: "")
    monkeypatch.delenv(KEY, raising=False)
    monkeypatch.setenv(f"VNX_OVERRIDE_{KEY[4:]}", "1")
    return root


def _write(root, rel="agents/backend-developer/CLAUDE.md", data=MARK.encode()):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _prompt(role="backend-developer"):
    return skill_context._inject_skill_context("T1", "Do the work.", role)


@pytest.mark.parametrize("role", ["backend-developer", "role-without-central-text"])
@pytest.mark.parametrize("legacy", [False, True])
def test_project_text_beside_the_role_text_once(project, monkeypatch, role, legacy):
    if legacy:
        monkeypatch.setattr(skill_context, "_try_prompt_assembler", lambda *a: None)
    _write(project, "scripts/lib/prompt_assembler.py", b"")
    before = _prompt(role)
    _write(project, f"agents/{role}/CLAUDE.md")
    after = _prompt(role)
    assert after.count(MARK) == 1 and after.count(HEAD) == 1
    assert after.index(HEAD) < after.index("Do the work.")
    assert legacy or after.startswith(before.split("\n\n---\n\nDISPATCH INSTRUCTION:")[0])
    assert "project role text" not in str(verify_role_applied(after, "T1", role).reason)


def test_fabric_reads_only_its_fabric_file(project):
    _write(project, "vnx_cli/_reexec.py", b"")
    _write(project, data=b"FLEET TEXT OF AGENTS")
    _write(project, "scripts/lib/prompts/roles/backend-developer.fabric.md")
    for switch in ("1", "0"):
        with pytest.MonkeyPatch.context() as patch:
            patch.setenv(f"VNX_OVERRIDE_{KEY[4:]}", switch)
            prompt = _prompt()
        assert prompt.count(MARK) == 1 and "FLEET TEXT OF AGENTS" not in prompt


@pytest.mark.parametrize("setting", ["0", None, "unreadable"])
def test_switched_off_keeps_the_prompt_and_says_so(project, monkeypatch, setting):
    _write(project, "scripts/lib/prompt_assembler.py", b"")
    before = _prompt()
    _write(project)
    monkeypatch.delenv(f"VNX_OVERRIDE_{KEY[4:]}")
    if setting == "0":
        monkeypatch.setenv(KEY, "0")
    if setting == "unreadable":
        def broken(pid, key):
            raise OSError("store is broken")
        monkeypatch.setattr(config_runtime, "strict_resolver", lambda: (broken, "p"))
    assert _prompt() == before
    verdict = verify_role_applied(before, "T1", "backend-developer")
    assert "exists and is switched off" in verdict.reason
    assert ("unreadable" in verdict.reason) is (setting == "unreadable")
    (project / "agents/backend-developer/CLAUDE.md").unlink()
    assert verify_role_applied(before, "T1", "backend-developer").role_applied is verdict.role_applied


@pytest.mark.parametrize("case, reason", [
    ("directory", "not a regular file"), ("bytes", "utf-8"), ("symlink", "leaves the project"),
    ("dangling", "No such file"), ("large", "larger than"), ("traversal", "path traversal"),
])
def test_unusable_file_refuses(project, case, reason):
    path = project / "agents" / "backend-developer" / "CLAUDE.md"
    path.parent.mkdir(parents=True)
    role = "../x" if case == "traversal" else "backend-developer"
    if case == "directory":
        path.mkdir()
    elif case == "bytes":
        path.write_bytes(b"\xff\xfe")
    elif case in ("symlink", "dangling"):
        outside = project.parent / "outside.md"
        if case == "symlink":
            outside.write_text(MARK)
        path.symlink_to(outside)
    elif case == "large":
        path.write_text("é" * 12_001)
    with pytest.raises(FailClosedBlockError, match=reason):
        _prompt(role)
    verdict = verify_role_applied("prompt", "T1", role)
    assert verdict.role_applied is False and reason in verdict.reason


def test_limit_is_inclusive_and_reviewer_gets_nothing(project):
    _write(project, data=("é" * 12_000).encode())
    assert "é" * 12_000 in _prompt()
    _write(project, "agents/review-gate/CLAUDE.md")
    assert MARK not in _prompt("review-gate")


def test_missing_project_text_fails_the_verdict(project):
    before = _prompt()
    assert verify_role_applied(before, "T1", "backend-developer").role_applied is True
    _write(project)
    verdict = verify_role_applied(before, "T1", "backend-developer")
    assert verdict.role_applied is False and "not in the final prompt" in verdict.reason
