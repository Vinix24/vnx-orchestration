#!/usr/bin/env python3
"""Tests for `vnx role sync` — provider-agnostic fleet-wide T0 role sync.

Dispatch-ID: 20260708-090921-rolesync-provider-agnostic

Covers the two blocking bugs fixed here and the new provider-agnostic feature:
  - Bug 1 (dual-CLI gap): `role sync` now exists on both the bash `bin/vnx` and
    the Python `vnx_cli` entry points, and both must agree.
  - Bug 2 (project resolution): `cmd_role_sync` no longer trusts the ambient
    $PROJECT_ROOT (which a standalone dev checkout of vnx-orchestration always
    collapses onto $VNX_HOME) — it resolves the target repo fresh from cwd's
    git root (or an explicit --project-dir) on every invocation.
  - Feature: --apply also mirrors the canonical role into a marked block in
    AGENTS.md (Codex) and GEMINI.md (Gemini/Kimi), alongside role-orchestrator.md,
    so a Codex/Kimi orchestrator session gets the same role as Claude.

Isolation: every test targets a throwaway tmp_path project via --project-dir or
an isolated cwd; a regression guard asserts the repo's own
.claude/terminals/T0/ is never touched.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
VNX = REPO / "bin" / "vnx"
SHIPPED_ROLE = REPO / ".claude" / "terminals" / "T0" / "role-orchestrator.md"

ROLE_MARKER_BEGIN = "<!-- VNX:BEGIN T0-ROLE -->"
ROLE_MARKER_END = "<!-- VNX:END T0-ROLE -->"
PB_BEGIN = "<!-- VNX:BEGIN T0-PLAYBOOK -->"
PB_END = "<!-- VNX:END T0-PLAYBOOK -->"
SHIPPED_PLAYBOOK = REPO / "skills" / "t0-orchestrator" / "SKILL.md"


@pytest.fixture(autouse=True)
def _mktemp_in_tmpdir(tmp_path_factory, monkeypatch):
    """macOS' bare ``mktemp`` ignores TMPDIR, and a builder sandbox refuses /var/folders."""
    shim = tmp_path_factory.mktemp("shim")
    (shim / "mktemp").write_text(
        "#!/bin/sh\n"
        f'case "$*" in ""|-d) exec {shutil.which("mktemp")} "$@" "${{TMPDIR:-/tmp}}/tmp.XXXXXX";; esac\n'
        f'exec {shutil.which("mktemp")} "$@"\n'
    )
    (shim / "mktemp").chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim}{os.pathsep}{os.environ['PATH']}")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _run_bash(*args: str, cwd: Path, env: dict = None):
    run_env = dict(os.environ)
    if env:
        run_env.update(env)
    return subprocess.run(
        ["bash", str(VNX), "role", "sync", *args],
        capture_output=True, text=True, cwd=str(cwd), env=run_env,
    )


def _run_python(*args: str, cwd: Path, env: dict = None):
    run_env = dict(os.environ)
    run_env["PYTHONPATH"] = str(REPO) + os.pathsep + run_env.get("PYTHONPATH", "")
    if env:
        run_env.update(env)
    return subprocess.run(
        [sys.executable, "-m", "vnx_cli.main", "role", "sync", *args],
        capture_output=True, text=True, cwd=str(cwd), env=run_env,
    )


def _init_git(path: Path):
    subprocess.run(["git", "init", "-q"], cwd=str(path), check=True)
    subprocess.run(["git", "config", "user.email", "test@test.local"], cwd=str(path), check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=str(path), check=True)


def _make_project(tmp_path: Path, name: str = "project") -> Path:
    """A bare project with a T0 terminal dir + a thin CLAUDE.md import, no role yet."""
    root = tmp_path / name
    t0 = root / ".claude" / "terminals" / "T0"
    t0.mkdir(parents=True)
    (t0 / "CLAUDE.md").write_text("@role-orchestrator.md\n")
    return root


def _backups(t0_dir: Path, basename: str):
    return sorted(t0_dir.glob(f"{basename}.bak.*"))


def _wire_sessionstart_hook(project: Path, hook_relpath: str):
    """Write a minimal .claude/settings.json that actually registers
    `hook_relpath` (e.g. ".claude/hooks/sessionstart.sh") in the
    SessionStart hooks config — the piece a hook FILE existing does not by
    itself prove (finding 1, codex round 2, 2026-07-16)."""
    settings_dir = project / ".claude"
    settings_dir.mkdir(parents=True, exist_ok=True)
    (settings_dir / "settings.json").write_text(
        '{\n'
        '  "hooks": {\n'
        '    "SessionStart": [\n'
        '      {\n'
        '        "matcher": "*",\n'
        '        "hooks": [\n'
        '          {\n'
        '            "type": "command",\n'
        f'            "command": "bash /abs/project/root/{hook_relpath}"\n'
        '          }\n'
        '        ]\n'
        '      }\n'
        '    ]\n'
        '  }\n'
        '}\n'
    )


# ---------------------------------------------------------------------------
# --dry-run default / --apply writes
# ---------------------------------------------------------------------------

class TestDryRunDefault:
    def test_dry_run_is_default_and_writes_nothing(self, tmp_path):
        project = _make_project(tmp_path)
        r = _run_bash("--project-dir", str(project), cwd=tmp_path)
        assert r.returncode == 0, r.stderr
        assert "dry-run" in (r.stdout + r.stderr)
        t0 = project / ".claude" / "terminals" / "T0"
        assert not (t0 / "role-orchestrator.md").exists()
        assert not (t0 / "AGENTS.md").exists()
        assert not (t0 / "GEMINI.md").exists()

    def test_explicit_dry_run_flag_writes_nothing(self, tmp_path):
        project = _make_project(tmp_path)
        r = _run_bash("--dry-run", "--project-dir", str(project), cwd=tmp_path)
        assert r.returncode == 0, r.stderr
        t0 = project / ".claude" / "terminals" / "T0"
        assert not (t0 / "role-orchestrator.md").exists()

    def test_apply_writes_all_three_provider_surfaces(self, tmp_path):
        project = _make_project(tmp_path)
        r = _run_bash("--apply", "--project-dir", str(project), cwd=tmp_path)
        assert r.returncode == 0, r.stderr
        t0 = project / ".claude" / "terminals" / "T0"
        assert (t0 / "role-orchestrator.md").read_text() == SHIPPED_ROLE.read_text()
        for provider_file in ("AGENTS.md", "GEMINI.md"):
            content = (t0 / provider_file).read_text()
            assert ROLE_MARKER_BEGIN in content
            assert ROLE_MARKER_END in content
            assert "T0 - VNX Master Orchestrator" in content
        # CLAUDE.md (the thin import) must never be touched by role sync.
        assert (t0 / "CLAUDE.md").read_text() == "@role-orchestrator.md\n"


# ---------------------------------------------------------------------------
# Tri-file write: AGENTS.md + GEMINI.md get the marked role block, idempotent
# ---------------------------------------------------------------------------

class TestTriFileWrite:
    def test_marked_block_contains_full_canonical_role(self, tmp_path):
        project = _make_project(tmp_path)
        _run_bash("--apply", "--project-dir", str(project), cwd=tmp_path)
        t0 = project / ".claude" / "terminals" / "T0"
        agents = (t0 / "AGENTS.md").read_text()
        start = agents.index(ROLE_MARKER_BEGIN) + len(ROLE_MARKER_BEGIN) + 1
        end = agents.index(ROLE_MARKER_END)
        block_body = agents[start:end]
        assert block_body.strip() == SHIPPED_ROLE.read_text().strip()

    def test_idempotent_on_reapply_no_new_backups_no_content_change(self, tmp_path):
        project = _make_project(tmp_path)
        _run_bash("--apply", "--project-dir", str(project), cwd=tmp_path)
        t0 = project / ".claude" / "terminals" / "T0"
        agents_before = (t0 / "AGENTS.md").read_text()
        gemini_before = (t0 / "GEMINI.md").read_text()

        r = _run_bash("--apply", "--project-dir", str(project), cwd=tmp_path)
        assert r.returncode == 0, r.stderr
        assert "already current" in (r.stdout + r.stderr).lower()
        assert (t0 / "AGENTS.md").read_text() == agents_before
        assert (t0 / "GEMINI.md").read_text() == gemini_before
        assert _backups(t0, "AGENTS.md") == []
        assert _backups(t0, "GEMINI.md") == []
        assert _backups(t0, "role-orchestrator.md") == []

    def test_preserves_content_outside_marker_block(self, tmp_path):
        """A hand-written AGENTS.md may carry other project instructions —
        role sync must only touch its own marked block."""
        project = _make_project(tmp_path)
        t0 = project / ".claude" / "terminals" / "T0"
        (t0 / "AGENTS.md").write_text("# Project Codex notes\n\nSome custom guidance.\n")
        _run_bash("--apply", "--project-dir", str(project), cwd=tmp_path)
        content = (t0 / "AGENTS.md").read_text()
        assert "# Project Codex notes" in content
        assert "Some custom guidance." in content
        assert ROLE_MARKER_BEGIN in content


# ---------------------------------------------------------------------------
# Backup-first + atomic replace
# ---------------------------------------------------------------------------

class TestBackupAndAtomicReplace:
    def test_backup_made_before_role_overwrite_and_holds_old_content(self, tmp_path):
        project = _make_project(tmp_path)
        t0 = project / ".claude" / "terminals" / "T0"
        (t0 / "role-orchestrator.md").write_text("OUTDATED ROLE CONTENT\n")

        r = _run_bash("--apply", "--project-dir", str(project), cwd=tmp_path)
        assert r.returncode == 0, r.stderr

        backups = _backups(t0, "role-orchestrator.md")
        assert len(backups) == 1
        assert backups[0].read_text() == "OUTDATED ROLE CONTENT\n"
        assert (t0 / "role-orchestrator.md").read_text() == SHIPPED_ROLE.read_text()

    def test_provider_file_backup_made_only_on_real_drift(self, tmp_path):
        project = _make_project(tmp_path)
        _run_bash("--apply", "--project-dir", str(project), cwd=tmp_path)
        t0 = project / ".claude" / "terminals" / "T0"

        # Corrupt the block body (not just append after it) to force real drift.
        agents = (t0 / "AGENTS.md").read_text()
        corrupted = agents.replace("T0 - VNX Master Orchestrator", "CORRUPTED TITLE")
        (t0 / "AGENTS.md").write_text(corrupted)

        r = _run_bash("--apply", "--project-dir", str(project), cwd=tmp_path)
        assert r.returncode == 0, r.stderr
        backups = _backups(t0, "AGENTS.md")
        assert len(backups) == 1
        assert "CORRUPTED TITLE" in backups[0].read_text()
        assert "CORRUPTED TITLE" not in (t0 / "AGENTS.md").read_text()

    def test_no_temp_files_left_behind(self, tmp_path):
        project = _make_project(tmp_path)
        _run_bash("--apply", "--project-dir", str(project), cwd=tmp_path)
        t0 = project / ".claude" / "terminals" / "T0"
        leftover = [p for p in t0.iterdir() if p.name.startswith(".role-orchestrator.")]
        assert leftover == []


# ---------------------------------------------------------------------------
# Consumer-repo resolution (Bug 2): targets cwd's repo, not VNX_HOME
# ---------------------------------------------------------------------------

class TestConsumerRepoResolution:
    def test_resolves_git_root_from_a_subdirectory_no_project_dir_flag(self, tmp_path):
        """The core Bug-2 regression: invoking with no --project-dir from a
        sub-directory of a consumer repo must resolve the repo's git ROOT, not
        the sub-directory and not VNX_HOME."""
        project = _make_project(tmp_path, "consumer")
        _init_git(project)
        subdir = project / "some" / "nested" / "dir"
        subdir.mkdir(parents=True)

        r = _run_bash("--apply", cwd=subdir)
        assert r.returncode == 0, r.stderr

        t0 = project / ".claude" / "terminals" / "T0"
        assert (t0 / "role-orchestrator.md").read_text() == SHIPPED_ROLE.read_text()
        # Must not have been written into the subdirectory itself.
        assert not (subdir / ".claude").exists()

    def test_absolute_path_invocation_from_consumer_repo_never_touches_vnx_home(self, tmp_path):
        """Reproduces the exact reported bug: `bash <vnx-checkout>/bin/vnx role
        sync` invoked by absolute path from within a consumer repo must target
        the consumer repo, never VNX_HOME (this repo's own checkout)."""
        project = _make_project(tmp_path, "consumer")
        _init_git(project)

        before = subprocess.run(
            ["git", "status", "--short", ".claude/terminals/T0/"],
            capture_output=True, text=True, cwd=str(REPO),
        ).stdout

        r = _run_bash("--apply", cwd=project)
        assert r.returncode == 0, r.stderr

        after = subprocess.run(
            ["git", "status", "--short", ".claude/terminals/T0/"],
            capture_output=True, text=True, cwd=str(REPO),
        ).stdout
        assert before == after, "role sync must never write into VNX_HOME's own checkout"
        assert not list(REPO.glob(".claude/terminals/T0/*.bak.*")), "no backup leak into VNX_HOME"

        t0 = project / ".claude" / "terminals" / "T0"
        assert (t0 / "role-orchestrator.md").exists()

    def test_project_dir_flag_overrides_cwd(self, tmp_path):
        project = _make_project(tmp_path, "consumer")
        unrelated_cwd = tmp_path / "elsewhere"
        unrelated_cwd.mkdir()

        r = _run_bash("--apply", "--project-dir", str(project), cwd=unrelated_cwd)
        assert r.returncode == 0, r.stderr

        t0 = project / ".claude" / "terminals" / "T0"
        assert (t0 / "role-orchestrator.md").exists()
        assert not (unrelated_cwd / ".claude").exists()

    def test_missing_project_t0_dir_errors(self, tmp_path):
        empty = tmp_path / "empty"
        empty.mkdir()
        r = _run_bash("--project-dir", str(empty), cwd=tmp_path)
        assert r.returncode != 0
        assert "bootstrap-terminals" in (r.stdout + r.stderr)


# ---------------------------------------------------------------------------
# t0-orchestrator invocability NOTE (F1 prevention): the shipped role's
# Mandatory Startup step needs the skill EITHER in-context (CLAUDE.md import)
# OR model-invocable (SKILL.md without disable-model-invocation: true). Role
# sync warns, never blocks, when a target project has neither.
# ---------------------------------------------------------------------------

class TestT0OrchestratorInvocabilityNote:
    def test_warns_when_target_has_neither_import_nor_invocable_skill(self, tmp_path):
        project = _make_project(tmp_path)
        r = _run_bash("--project-dir", str(project), cwd=tmp_path)
        assert r.returncode == 0, r.stderr
        out = r.stdout + r.stderr
        assert "does not import the t0-orchestrator skill body" in out
        assert "t0_role_audit.sh --static" in out

    def test_silent_when_target_imports_the_skill_body(self, tmp_path):
        project = _make_project(tmp_path)
        t0 = project / ".claude" / "terminals" / "T0"
        (t0 / "CLAUDE.md").write_text(
            "@role-orchestrator.md\n@../../skills/t0-orchestrator/SKILL.md\n"
        )
        r = _run_bash("--project-dir", str(project), cwd=tmp_path)
        assert r.returncode == 0, r.stderr
        assert "does not import the t0-orchestrator skill body" not in (r.stdout + r.stderr)

    def test_silent_when_target_skill_is_model_invocable(self, tmp_path):
        project = _make_project(tmp_path)
        skill_dir = project / ".claude" / "skills" / "t0-orchestrator"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: t0-orchestrator\ndescription: test\n---\n\nplaybook body\n"
        )
        r = _run_bash("--project-dir", str(project), cwd=tmp_path)
        assert r.returncode == 0, r.stderr
        assert "does not import the t0-orchestrator skill body" not in (r.stdout + r.stderr)

    def test_silent_when_target_has_hook_injection_for_skill(self, tmp_path):
        """Finding 0 mechanism change: the playbook body now reaches T0 via
        the SessionStart hook, not a CLAUDE.md `@`-import — the NOTE-check
        must recognize that as satisfying the condition too. This also
        requires (finding 1, codex round 2, 2026-07-16) that the hook is
        actually wired into .claude/settings.json's SessionStart config —
        a hook file existing and referencing the skill is not enough by
        itself."""
        project = _make_project(tmp_path)
        skill_dir = project / ".claude" / "skills" / "t0-orchestrator"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: t0-orchestrator\ndescription: test\ndisable-model-invocation: true\n---\n\nplaybook body\n"
        )
        hooks_dir = project / ".claude" / "hooks"
        hooks_dir.mkdir(parents=True)
        (hooks_dir / "sessionstart.sh").write_text(
            "#!/usr/bin/env bash\ncat \"$PROJECT_ROOT/.claude/skills/t0-orchestrator/SKILL.md\"\n"
        )
        _wire_sessionstart_hook(project, ".claude/hooks/sessionstart.sh")
        r = _run_bash("--project-dir", str(project), cwd=tmp_path)
        assert r.returncode == 0, r.stderr
        assert "does not import the t0-orchestrator skill body" not in (r.stdout + r.stderr)

    def test_warns_when_hook_present_and_referencing_skill_but_settings_do_not_wire_it(self, tmp_path):
        """Finding 1 (codex round 2, 2026-07-16): a hook script existing and
        correctly referencing the skill is not proof Claude Code runs it —
        this repo's own fabric-source hooks/sessionstart.sh does exactly
        this and its .claude/settings.json never calls it. No settings.json
        at all (and no settings template) here, mirroring that gap."""
        project = _make_project(tmp_path)
        skill_dir = project / ".claude" / "skills" / "t0-orchestrator"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: t0-orchestrator\ndescription: test\ndisable-model-invocation: true\n---\n\nplaybook body\n"
        )
        hooks_dir = project / ".claude" / "hooks"
        hooks_dir.mkdir(parents=True)
        (hooks_dir / "sessionstart.sh").write_text(
            "#!/usr/bin/env bash\ncat \"$PROJECT_ROOT/.claude/skills/t0-orchestrator/SKILL.md\"\n"
        )
        r = _run_bash("--project-dir", str(project), cwd=tmp_path)
        assert r.returncode == 0, r.stderr
        assert "does not import the t0-orchestrator skill body" in (r.stdout + r.stderr)

    def test_warns_when_settings_json_reference_to_hook_is_commented_out(self, tmp_path):
        """A commented-out reference to the hook path inside the command
        string must not count as wired."""
        project = _make_project(tmp_path)
        skill_dir = project / ".claude" / "skills" / "t0-orchestrator"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: t0-orchestrator\ndescription: test\ndisable-model-invocation: true\n---\n\nplaybook body\n"
        )
        hooks_dir = project / ".claude" / "hooks"
        hooks_dir.mkdir(parents=True)
        (hooks_dir / "sessionstart.sh").write_text(
            "#!/usr/bin/env bash\ncat \"$PROJECT_ROOT/.claude/skills/t0-orchestrator/SKILL.md\"\n"
        )
        settings_dir = project / ".claude"
        (settings_dir / "settings.json").write_text(
            '{\n'
            '  "hooks": {\n'
            '    "SessionStart": [\n'
            '      {\n'
            '        "matcher": "*",\n'
            '        "hooks": [\n'
            '          {\n'
            '            "type": "command",\n'
            '            "command": "bash -c \'# exec bash .claude/hooks/sessionstart.sh\'"\n'
            '          }\n'
            '        ]\n'
            '      }\n'
            '    ]\n'
            '  }\n'
            '}\n'
        )
        r = _run_bash("--project-dir", str(project), cwd=tmp_path)
        assert r.returncode == 0, r.stderr
        assert "does not import the t0-orchestrator skill body" in (r.stdout + r.stderr)

    def test_warns_when_hook_present_but_not_referencing_the_skill(self, tmp_path):
        project = _make_project(tmp_path)
        skill_dir = project / ".claude" / "skills" / "t0-orchestrator"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: t0-orchestrator\ndescription: test\ndisable-model-invocation: true\n---\n\nplaybook body\n"
        )
        hooks_dir = project / ".claude" / "hooks"
        hooks_dir.mkdir(parents=True)
        (hooks_dir / "sessionstart.sh").write_text("#!/usr/bin/env bash\necho '{}'\n")
        r = _run_bash("--project-dir", str(project), cwd=tmp_path)
        assert r.returncode == 0, r.stderr
        assert "does not import the t0-orchestrator skill body" in (r.stdout + r.stderr)

    def test_warns_when_skill_md_missing_even_if_hook_wired_and_references_it(self, tmp_path):
        """Finding 4 (2026-07-16 r4): a wired hook whose TEXT references the
        skill's SKILL.md path is not proof that file actually exists — no
        SKILL.md at all here (the sales-copilot case), yet the hook-injection
        check only grepped hook text and never confirmed SKILL.md existed on
        disk, so the NOTE stayed silent instead of warning like the static
        audit's SKILL-UNLOADABLE already does for this exact case."""
        project = _make_project(tmp_path)
        hooks_dir = project / ".claude" / "hooks"
        hooks_dir.mkdir(parents=True)
        (hooks_dir / "sessionstart.sh").write_text(
            "#!/usr/bin/env bash\ncat \"$PROJECT_ROOT/.claude/skills/t0-orchestrator/SKILL.md\"\n"
        )
        _wire_sessionstart_hook(project, ".claude/hooks/sessionstart.sh")
        r = _run_bash("--project-dir", str(project), cwd=tmp_path)
        assert r.returncode == 0, r.stderr
        assert "does not import the t0-orchestrator skill body" in (r.stdout + r.stderr)


# ---------------------------------------------------------------------------
# Finding 3 (codex, 2026-07-16): the awk frontmatter check matched
# `disable-model-invocation: true` anywhere in the frontmatter block
# (comments, description text) instead of anchoring on the real key.
# ---------------------------------------------------------------------------

class TestFrontmatterAnchorIgnoresMentionsAndComments:
    def test_silent_when_description_merely_mentions_the_disable_string(self, tmp_path):
        project = _make_project(tmp_path)
        skill_dir = project / ".claude" / "skills" / "t0-orchestrator"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: t0-orchestrator\n"
            'description: "Docs note: disable-model-invocation: true is an example flag."\n'
            "---\n\nplaybook body\n"
        )
        r = _run_bash("--project-dir", str(project), cwd=tmp_path)
        assert r.returncode == 0, r.stderr
        assert "does not import the t0-orchestrator skill body" not in (r.stdout + r.stderr)

    def test_silent_when_disable_line_is_commented_out(self, tmp_path):
        project = _make_project(tmp_path)
        skill_dir = project / ".claude" / "skills" / "t0-orchestrator"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: t0-orchestrator\ndescription: test\n"
            "# disable-model-invocation: true  (left as documentation)\n"
            "---\n\nplaybook body\n"
        )
        r = _run_bash("--project-dir", str(project), cwd=tmp_path)
        assert r.returncode == 0, r.stderr
        assert "does not import the t0-orchestrator skill body" not in (r.stdout + r.stderr)

    def test_still_warns_on_a_real_disable_key(self, tmp_path):
        project = _make_project(tmp_path)
        skill_dir = project / ".claude" / "skills" / "t0-orchestrator"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: t0-orchestrator\ndescription: test\ndisable-model-invocation: true\n---\n\nplaybook body\n"
        )
        r = _run_bash("--project-dir", str(project), cwd=tmp_path)
        assert r.returncode == 0, r.stderr
        assert "does not import the t0-orchestrator skill body" in (r.stdout + r.stderr)


# ---------------------------------------------------------------------------
# VNX_HOME guard still refuses in-place (central install only)
# ---------------------------------------------------------------------------

@pytest.fixture
def fake_central_vnx_home(tmp_path):
    """A minimal, self-contained central-install VNX_HOME: real copies (not
    symlinks — vnx_paths.sh resolves via `pwd -P`, which would follow a symlink
    straight back to the real repo) of just what cmd_role_sync needs, marked
    with .vnx-install-mode=central so `_guard_not_vnx_home` engages. Deliberately
    omits scripts/lib/vnx_paths.sh so bin/vnx's inline fallback resolver (which
    mirrors the same central-install detection) is exercised instead.
    """
    home = tmp_path / "fake-vnx-home"
    (home / "bin").mkdir(parents=True)
    (home / "scripts" / "lib").mkdir(parents=True)
    (home / ".claude" / "terminals" / "T0").mkdir(parents=True)

    (home / "bin" / "vnx").write_text(VNX.read_text())
    (home / "bin" / "vnx").chmod(0o755)
    for helper in ("vnx_marked_blocks.sh", "t0_playbook.py", "atomic_io.py"):
        (home / "scripts" / "lib" / helper).write_text((REPO / "scripts" / "lib" / helper).read_text())
    (home / ".claude" / "terminals" / "T0" / "role-orchestrator.md").write_text(
        SHIPPED_ROLE.read_text()
    )
    (home / ".vnx-install-mode").write_text("central\n")
    # VNX_HOME must be its own git repo root for the central-install branch of
    # the resolver to engage at all (mirrors a real central install, which is
    # a git clone per scripts/lib update.py) — otherwise the resolver falls
    # through to a different branch entirely and VNX_CANONICAL_ROOT collapses
    # onto VNX_HOME regardless of cwd, a resolver quirk unrelated to role sync.
    _init_git(home)
    return home


class TestVnxHomeGuard:
    def test_refuses_when_target_equals_vnx_home(self, fake_central_vnx_home, tmp_path):
        neutral_cwd = tmp_path / "neutral"
        neutral_cwd.mkdir()
        r = subprocess.run(
            ["bash", str(fake_central_vnx_home / "bin" / "vnx"), "role", "sync",
             "--apply", "--project-dir", str(fake_central_vnx_home)],
            capture_output=True, text=True, cwd=str(neutral_cwd),
        )
        assert r.returncode != 0
        assert "immutable central install" in (r.stdout + r.stderr)
        assert not (fake_central_vnx_home / ".claude" / "terminals" / "T0" / "AGENTS.md").exists()

    def test_allows_a_different_target_under_the_same_central_install(self, fake_central_vnx_home, tmp_path):
        consumer = _make_project(tmp_path, "consumer")
        r = subprocess.run(
            ["bash", str(fake_central_vnx_home / "bin" / "vnx"), "role", "sync",
             "--apply", "--project-dir", str(consumer)],
            capture_output=True, text=True, cwd=str(tmp_path),
        )
        assert r.returncode == 0, r.stderr
        assert (consumer / ".claude" / "terminals" / "T0" / "role-orchestrator.md").exists()


# ---------------------------------------------------------------------------
# Dual-CLI parity: bash and Python (vnx_cli) produce the same result
# ---------------------------------------------------------------------------

class TestDualCliParity:
    def test_python_cli_delegates_and_agrees_with_bash(self, tmp_path):
        bash_project = _make_project(tmp_path, "bash_target")
        python_project = _make_project(tmp_path, "python_target")

        r_bash = _run_bash("--apply", "--project-dir", str(bash_project), cwd=tmp_path)
        assert r_bash.returncode == 0, r_bash.stderr

        r_python = _run_python("--apply", "--project-dir", str(python_project), cwd=tmp_path)
        assert r_python.returncode == 0, r_python.stderr

        bash_t0 = bash_project / ".claude" / "terminals" / "T0"
        python_t0 = python_project / ".claude" / "terminals" / "T0"
        for name in ("role-orchestrator.md", "AGENTS.md", "GEMINI.md"):
            assert (bash_t0 / name).read_text() == (python_t0 / name).read_text(), (
                f"{name} diverged between bash bin/vnx and python vnx_cli"
            )

    def test_python_cli_dry_run_default_matches_bash(self, tmp_path):
        bash_project = _make_project(tmp_path, "bash_target")
        python_project = _make_project(tmp_path, "python_target")

        r_bash = _run_bash("--project-dir", str(bash_project), cwd=tmp_path)
        r_python = _run_python("--project-dir", str(python_project), cwd=tmp_path)

        assert r_bash.returncode == 0 and r_python.returncode == 0
        assert "dry-run" in (r_bash.stdout + r_bash.stderr)
        assert "dry-run" in (r_python.stdout + r_python.stderr)
        assert not (bash_project / ".claude" / "terminals" / "T0" / "role-orchestrator.md").exists()
        assert not (python_project / ".claude" / "terminals" / "T0" / "role-orchestrator.md").exists()

    def test_python_cli_errors_gracefully_without_a_vnx_home(self, tmp_path, monkeypatch):
        """If bin/vnx cannot be found from the resolved engine root, the Python
        CLI must fail loud with a clear message, never silently no-op."""
        project = _make_project(tmp_path, "consumer")
        fake_engine_root = tmp_path / "no-bin-here"
        fake_engine_root.mkdir()

        env = dict(os.environ)
        env["PYTHONPATH"] = str(REPO) + os.pathsep + env.get("PYTHONPATH", "")
        script = (
            "import sys; from unittest.mock import patch; "
            "from vnx_cli import _engine; "
            f"patch.object(_engine, 'engine_root', return_value=__import__('pathlib').Path({str(fake_engine_root)!r})).start(); "
            "from vnx_cli.main import main; "
            f"sys.argv = ['vnx', 'role', 'sync', '--project-dir', {str(project)!r}]; "
            "main()"
        )
        r = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True, text=True, cwd=str(tmp_path), env=env,
        )
        assert r.returncode != 0
        assert "not found" in (r.stdout + r.stderr).lower()


# ---------------------------------------------------------------------------
# OI-1228: sync-vervuiling. `vnx role sync --apply` mirrors the canonical role
# into .claude/terminals/T0/AGENTS.md (Codex) and GEMINI.md (Gemini/Kimi).
# Disposition: IGNORE — they are generated mirrors of the tracked
# role-orchestrator.md, so a git copy would be redundant and would drift.
# Without the ignore rule, every fresh sync leaves two untracked files and
# merge_preflight.sh Check 1 (git cleanliness) blocks the merge.
# ---------------------------------------------------------------------------

TERMINAL_PROVIDER_MIRRORS = (
    ".claude/terminals/T0/AGENTS.md",
    ".claude/terminals/T0/GEMINI.md",
)


class TestSyncGitCleanliness:
    def test_repo_gitignore_ignores_terminals_provider_mirrors(self):
        """This repo's own .gitignore must cover the two provider mirrors, or a
        dev checkout of vnx-orchestration re-pollutes its working copy on every
        sync. Pins the IGNORE disposition at its source (the repo .gitignore,
        not a global excludesfile)."""
        for rel in TERMINAL_PROVIDER_MIRRORS:
            r = subprocess.run(
                ["git", "check-ignore", "-v", "--no-index", rel],
                capture_output=True, text=True, cwd=str(REPO),
            )
            assert r.returncode == 0, f"{rel} is not git-ignored (OI-1228)"
            assert rel in r.stdout
            assert ".gitignore" in r.stdout, (
                f"{rel} ignored by {r.stdout.strip()!r}, not this repo's .gitignore"
            )

    def test_apply_leaves_working_tree_clean_when_source_is_tracked(self, tmp_path):
        """End-to-end, faithful to the real repo: the authored source
        (CLAUDE.md + role-orchestrator.md) is committed first, so a fresh
        `vnx role sync --apply` that materializes the provider mirrors must
        leave `git status --porcelain` empty — the exact signal
        merge_preflight.sh Check 1 reads. With the mirrors untracked they would
        appear here as `?? .claude/terminals/T0/AGENTS.md` (see the negative
        control below)."""
        project = _make_project(tmp_path, "consumer")
        _init_git(project)
        (project / ".gitignore").write_text((REPO / ".gitignore").read_text())

        t0 = project / ".claude" / "terminals" / "T0"
        (t0 / "role-orchestrator.md").write_text(SHIPPED_ROLE.read_text())
        subprocess.run(["git", "add", ".claude", ".gitignore"], cwd=str(project), check=True)
        subprocess.run(["git", "commit", "-q", "-m", "track authored source"], cwd=str(project), check=True)

        r = _run_bash("--apply", "--project-dir", str(project), cwd=tmp_path)
        assert r.returncode == 0, r.stderr

        assert (t0 / "AGENTS.md").exists()
        assert (t0 / "GEMINI.md").exists()

        status = subprocess.run(
            ["git", "status", "--porcelain"], capture_output=True, text=True, cwd=str(project),
        ).stdout
        assert status == ""

    def test_without_ignore_rule_the_mirrors_do_pollute(self, tmp_path):
        """Negative control: the same sync against a project whose .gitignore
        does NOT ignore the mirrors leaves them untracked. Proves the clean
        assertion above is produced by the ignore rule, not by a vacuous pass
        (git collapses an all-untracked directory, so a project with no tracked
        source would mask the pollution)."""
        project = _make_project(tmp_path, "consumer")
        _init_git(project)
        # Deliberately no .gitignore.

        t0 = project / ".claude" / "terminals" / "T0"
        (t0 / "role-orchestrator.md").write_text(SHIPPED_ROLE.read_text())
        subprocess.run(["git", "add", ".claude"], cwd=str(project), check=True)
        subprocess.run(["git", "commit", "-q", "-m", "track authored source"], cwd=str(project), check=True)

        r = _run_bash("--apply", "--project-dir", str(project), cwd=tmp_path)
        assert r.returncode == 0, r.stderr

        status = subprocess.run(
            ["git", "status", "--porcelain"], capture_output=True, text=True, cwd=str(project),
        ).stdout
        assert ".claude/terminals/T0/AGENTS.md" in status
        assert ".claude/terminals/T0/GEMINI.md" in status


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))


# ---------------------------------------------------------------------------
# T0-PLAYBOOK pointer block (ADR-058, skills-port SP-3)
# ---------------------------------------------------------------------------

def _pb_block(text: str) -> str:
    return text[text.index(PB_BEGIN):text.index(PB_END) + len(PB_END)]


class TestPlaybookPointerBlock:
    def test_apply_writes_pointer_with_path_source_and_sha_of_the_named_file(self, tmp_path):
        import hashlib
        project = _make_project(tmp_path)
        r = _run_bash("--apply", "--project-dir", str(project), cwd=tmp_path)
        assert r.returncode == 0, r.stderr
        t0 = project / ".claude" / "terminals" / "T0"
        for name in ("AGENTS.md", "GEMINI.md"):
            content = (t0 / name).read_text()
            assert content.count(PB_BEGIN) == 1, name
            block = _pb_block(content)
            assert f"path: {SHIPPED_PLAYBOOK.resolve()}" in block
            assert "source_id: fabric" in block
            named = Path(next(l for l in block.splitlines() if l.startswith("path: "))[6:])
            assert f"sha256: {hashlib.sha256(named.read_bytes()).hexdigest()}" in block

    def test_second_apply_changes_no_byte_and_makes_no_backup(self, tmp_path):
        project = _make_project(tmp_path)
        t0 = project / ".claude" / "terminals" / "T0"
        _run_bash("--apply", "--project-dir", str(project), cwd=tmp_path)
        before = {n: (t0 / n).read_bytes() for n in ("AGENTS.md", "GEMINI.md", "CLAUDE.md")}
        r = _run_bash("--apply", "--project-dir", str(project), cwd=tmp_path)
        assert r.returncode == 0, r.stderr
        assert {n: (t0 / n).read_bytes() for n in before} == before
        assert _backups(t0, "AGENTS.md") == [] and _backups(t0, "GEMINI.md") == []


    def test_role_block_is_byte_identical_with_or_without_the_playbook_block(self, tmp_path):
        project = _make_project(tmp_path)
        _run_bash("--apply", "--project-dir", str(project), cwd=tmp_path)
        agents = (project / ".claude" / "terminals" / "T0" / "AGENTS.md").read_text()
        role_block = agents[agents.index(ROLE_MARKER_BEGIN):agents.index(ROLE_MARKER_END) + len(ROLE_MARKER_END)]
        assert role_block == ROLE_MARKER_BEGIN + "\n" + SHIPPED_ROLE.read_text() + ROLE_MARKER_END


    def test_stale_block_is_refreshed(self, tmp_path):
        project = _make_project(tmp_path)
        t0 = project / ".claude" / "terminals" / "T0"
        _run_bash("--apply", "--project-dir", str(project), cwd=tmp_path)
        agents = (t0 / "AGENTS.md").read_text()
        (t0 / "AGENTS.md").write_text(agents.replace("source_id: fabric", "source_id: installed"))
        _run_bash("--apply", "--project-dir", str(project), cwd=tmp_path)
        assert "source_id: fabric" in (t0 / "AGENTS.md").read_text()

    def test_worker_terminals_get_no_playbook_block(self, tmp_path):
        project = _make_project(tmp_path)
        for t in ("T1", "T2", "T3"):
            d = project / ".claude" / "terminals" / t
            d.mkdir(parents=True)
            (d / "AGENTS.md").write_text("worker\n")
        _run_bash("--apply", "--project-dir", str(project), cwd=tmp_path)
        for t in ("T1", "T2", "T3"):
            assert (project / ".claude" / "terminals" / t / "AGENTS.md").read_text() == "worker\n"

    def test_missing_source_says_so_on_stderr_writes_no_block_and_still_syncs_the_role(self, tmp_path):
        # A VNX_HOME copy with the role but without skills/ and without a playbook
        # anywhere on the probe path; HOME is empty so step (c) cannot match.
        fake = tmp_path / "vnxhome"
        for rel in ("bin", "scripts", ".claude/terminals/T0"):
            (fake / rel).mkdir(parents=True)
        (fake / "scripts" / "lib").mkdir()
        for f in ("t0_playbook.py", "atomic_io.py", "vnx_paths.py", "vnx_marked_blocks.sh"):
            (fake / "scripts" / "lib" / f).write_text((REPO / "scripts" / "lib" / f).read_text())
        (fake / ".claude/terminals/T0/role-orchestrator.md").write_text(SHIPPED_ROLE.read_text())
        (fake / "bin" / "vnx").write_text(VNX.read_text())
        home = tmp_path / "home"
        home.mkdir()
        project = _make_project(tmp_path)
        r = subprocess.run(
            ["bash", str(fake / "bin" / "vnx"), "role", "sync", "--apply", "--project-dir", str(project)],
            capture_output=True, text=True, cwd=str(tmp_path),
            env={**os.environ, "HOME": str(home)},
        )
        t0 = project / ".claude" / "terminals" / "T0"
        assert r.returncode == 0, r.stderr
        assert "T0 PLAYBOOK SOURCE MISSING" in r.stderr
        assert PB_BEGIN not in (t0 / "AGENTS.md").read_text()
        assert ROLE_MARKER_BEGIN in (t0 / "AGENTS.md").read_text()
