#!/usr/bin/env python3
"""Tests for `vnx init` CLI command (A-11 PR-1 scaffold).

Validates the .claude/ skeleton, local .vnx-data/ layout, .vnx-version pin,
root CLAUDE.md, and safety/idempotency semantics.
"""

import argparse
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from vnx_cli.commands.init_cmd import vnx_init
from vnx_cli import __version__
from vnx_cli._engine import resolve_data_root
from launchd_test_support import make_central_engine  # noqa: E402


def _args(tmp_path, **overrides):
    ns = argparse.Namespace(
        project_path=None,
        project_dir=str(tmp_path),
        project_id=None,
        template="default",
        force=False,
        non_interactive=False,
        set_version=None,
    )
    for k, v in overrides.items():
        setattr(ns, k, v)
    return ns


@pytest.fixture(autouse=True)
def _own_sys_path(monkeypatch):
    monkeypatch.setattr(sys, "path", sys.path[:])  # init adds the folders of the engine it runs


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path_factory, monkeypatch):
    """`vnx init` writes ~/.claude.json: never the operator's."""
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("user_home")))


class TestVnxInitCli:
    def test_init_creates_claude_dir(self, tmp_path):
        rc = vnx_init(_args(tmp_path))
        assert rc == 0
        assert (tmp_path / ".claude" / "terminals" / "T0" / "CLAUDE.md").is_file()
        assert (tmp_path / ".claude" / "skills").is_dir()
        assert (tmp_path / ".claude" / "settings.json").is_file()

    def test_init_creates_vnx_data_dir(self, tmp_path, monkeypatch):
        # Force the data root to be project-local so we can assert local layout.
        local_data = tmp_path / ".vnx-data"
        monkeypatch.setenv("VNX_DATA_DIR_EXPLICIT", "1")
        monkeypatch.setenv("VNX_DATA_DIR", str(local_data))

        rc = vnx_init(_args(tmp_path))
        assert rc == 0
        assert local_data.is_dir()
        assert (local_data / "dispatches" / "pending").is_dir()
        assert (local_data / "dispatches" / "active").is_dir()
        assert (local_data / "dispatches" / "completed").is_dir()
        assert (local_data / "events").is_dir()
        assert (local_data / "unified_reports").is_dir()

    def test_init_no_local_vnx_data_when_external_root(self, tmp_path, tmp_path_factory, monkeypatch):
        # When data_root is outside the project dir, vnx init must NOT create
        # a local .vnx-data/ — that would cause the resolver to prefer the
        # local dir on the next call, contradicting the config (PR-PIP-2).
        external_data = tmp_path_factory.mktemp("external_data")
        monkeypatch.setenv("VNX_DATA_DIR_EXPLICIT", "1")
        monkeypatch.setenv("VNX_DATA_DIR", str(external_data))

        rc = vnx_init(_args(tmp_path))
        assert rc == 0
        assert not (tmp_path / ".vnx-data").exists(), (
            "Local .vnx-data must not be created when data root is outside the project"
        )

    def test_init_reported_path_matches_resolver(self, tmp_path, tmp_path_factory, monkeypatch):
        # Core consistency invariant: what init writes into config.yml must
        # equal what resolve_data_root returns post-init (no drift).
        external_data = tmp_path_factory.mktemp("external_data")
        monkeypatch.setenv("VNX_DATA_DIR_EXPLICIT", "1")
        monkeypatch.setenv("VNX_DATA_DIR", str(external_data))

        rc = vnx_init(_args(tmp_path))
        assert rc == 0

        config_text = (tmp_path / ".vnx" / "config.yml").read_text()
        config_data_dir = None
        for line in config_text.splitlines():
            stripped = line.strip()
            if stripped.startswith("vnx_data_dir:"):
                config_data_dir = Path(stripped.split('"')[1]).resolve()
                break
        assert config_data_dir is not None, "config.yml must contain vnx_data_dir"

        resolved = resolve_data_root(tmp_path)
        assert config_data_dir == resolved, (
            f"Path drift: init configured {config_data_dir!r} "
            f"but resolver returned {resolved!r}"
        )

    def test_init_writes_vnx_version(self, tmp_path):
        rc = vnx_init(_args(tmp_path))
        assert rc == 0
        version_file = tmp_path / ".vnx-version"
        assert version_file.is_file()
        assert version_file.read_text().strip() == __version__

    def test_init_idempotent_with_force(self, tmp_path):
        vnx_init(_args(tmp_path))
        original = (tmp_path / "CLAUDE.md").read_text()
        (tmp_path / "CLAUDE.md").write_text("modified")

        rc = vnx_init(_args(tmp_path, force=True))
        assert rc == 0
        assert (tmp_path / "CLAUDE.md").read_text() == original

    def test_init_aborts_on_existing_without_force(self, tmp_path):
        vnx_init(_args(tmp_path))
        rc = vnx_init(_args(tmp_path))
        assert rc != 0

    def test_init_minimal_template(self, tmp_path):
        rc = vnx_init(_args(tmp_path, template="minimal"))
        assert rc == 0
        assert (tmp_path / ".claude" / "terminals" / "T0" / "CLAUDE.md").is_file()
        assert (tmp_path / ".vnx-version").is_file()

    def test_init_force_preserves_existing_pin(self, tmp_path):
        # The direct cause of the fleet version-pin drift incident: a fleet-lift
        # running `vnx init --force` per project must NOT reset an operator's
        # pin back to the running package version.
        vnx_init(_args(tmp_path))
        version_file = tmp_path / ".vnx-version"
        version_file.write_text("v1.3.0\n")

        rc = vnx_init(_args(tmp_path, force=True))
        assert rc == 0
        assert version_file.read_text().strip() == "v1.3.0"

    def test_init_force_preserves_customized_settings(self, tmp_path):
        # OI-695: settings.json is project-owned (custom env, permissions,
        # hooks). `vnx init --force` must NOT clobber it with the scaffold
        # template — same contract as the .vnx-version pin. Operators refresh
        # the VNX-owned keys via `vnx regen-settings --merge`.
        import json

        rc = vnx_init(_args(tmp_path))
        assert rc == 0
        settings_path = tmp_path / ".claude" / "settings.json"
        custom = json.loads(settings_path.read_text(encoding="utf-8"))
        custom.setdefault("env", {})["PYTHONPATH"] = "/custom/venv"
        custom["permissions"]["allow"] = custom["permissions"]["allow"] + ["Bash(custom-tool)"]
        custom["myCustomKey"] = "keep-me"
        settings_path.write_text(json.dumps(custom, indent=2), encoding="utf-8")

        rc = vnx_init(_args(tmp_path, force=True))
        assert rc == 0
        after = json.loads(settings_path.read_text(encoding="utf-8"))
        assert after.get("myCustomKey") == "keep-me", "project-owned key clobbered by --force"
        assert after.get("env", {}).get("PYTHONPATH") == "/custom/venv"
        assert "Bash(custom-tool)" in after["permissions"]["allow"]

    def test_init_force_without_set_version_never_writes_running_version(self, tmp_path):
        vnx_init(_args(tmp_path))
        version_file = tmp_path / ".vnx-version"
        pinned = "v1.3.0"
        assert pinned != __version__, "test fixture must pin a version other than the running one"
        version_file.write_text(pinned + "\n")

        rc = vnx_init(_args(tmp_path, force=True))
        assert rc == 0
        assert version_file.read_text().strip() == pinned
        assert version_file.read_text().strip() != __version__

    def test_init_set_version_repins_existing(self, tmp_path):
        vnx_init(_args(tmp_path))
        version_file = tmp_path / ".vnx-version"
        version_file.write_text("v1.3.0\n")

        rc = vnx_init(_args(tmp_path, force=True, set_version="v1.4.0"))
        assert rc == 0
        assert version_file.read_text().strip() == "v1.4.0"

    def test_init_set_version_on_fresh_init(self, tmp_path):
        rc = vnx_init(_args(tmp_path, set_version="v1.4.0"))
        assert rc == 0
        version_file = tmp_path / ".vnx-version"
        assert version_file.read_text().strip() == "v1.4.0"

    def test_init_set_version_rejects_invalid_format(self, tmp_path):
        rc = vnx_init(_args(tmp_path, set_version="not a valid pin"))
        assert rc != 0
        assert not (tmp_path / ".vnx-version").exists()

    def test_init_set_version_without_force_on_existing_still_aborts(self, tmp_path):
        # --set-version does not bypass the existing-init safety gate; an
        # operator repinning an already-initialised project still needs
        # --force too (consistent with every other scaffold file).
        vnx_init(_args(tmp_path))
        rc = vnx_init(_args(tmp_path, set_version="v1.4.0"))
        assert rc != 0
        assert (tmp_path / ".vnx-version").read_text().strip() == __version__

    def test_init_project_path_positional(self, tmp_path):
        ns = argparse.Namespace(
            project_path=str(tmp_path),
            project_dir=".",
            project_id=None,
            template="default",
            force=False,
            non_interactive=False,
        )
        rc = vnx_init(ns)
        assert rc == 0
        assert (tmp_path / ".vnx-version").is_file()


class TestVnxInitAtomicWriteSafety:
    """Symlink-TOCTOU regression tests for the atomic temp-write path."""

    def test_init_ignores_pre_planted_vnx_version_tmp_symlink(self, tmp_path, tmp_path_factory):
        """A pre-existing .vnx-version.tmp symlink must not be followed or
        truncated; the real .vnx-version is still written atomically.
        """
        outside = tmp_path_factory.mktemp("outside") / "target.txt"
        outside.write_text("do-not-touch\n")

        planted = tmp_path / ".vnx-version.tmp"
        planted.symlink_to(outside)

        rc = vnx_init(_args(tmp_path))
        assert rc == 0

        # The symlink target outside the repo must be untouched.
        assert outside.read_text() == "do-not-touch\n"

        # The actual pin file must exist and contain the current version.
        version_file = tmp_path / ".vnx-version"
        assert version_file.is_file()
        assert version_file.read_text().strip() == __version__
        assert not version_file.is_symlink()

        # The planted symlink may be left behind; it must not be the pin.
        if planted.exists():
            assert planted.resolve() != version_file.resolve()


class TestVnxInitSymlinkHardening:
    """init-scaffold-symlink-hardening: every scaffold write is atomic +
    symlink-safe (refuses escaping parent symlinks and symlink targets)."""

    def test_escaping_parent_symlink_refused(self, tmp_path, tmp_path_factory):
        # agents/ is a pre-planted symlink pointing OUTSIDE the project root:
        # the agents/ scaffold writes must be refused, nothing lands outside.
        outside = tmp_path_factory.mktemp("outside")
        (tmp_path / "agents").symlink_to(outside, target_is_directory=True)

        rc = vnx_init(_args(tmp_path))
        assert rc != 0
        assert not (outside / "README.md").exists()
        assert not (outside / "CLAUDE.md.template").exists()

    def test_escaping_parent_symlink_error_names_component(
        self, tmp_path, tmp_path_factory, capsys
    ):
        outside = tmp_path_factory.mktemp("outside")
        (tmp_path / "agents").symlink_to(outside, target_is_directory=True)

        rc = vnx_init(_args(tmp_path))
        assert rc != 0
        err = capsys.readouterr().err
        assert "symlink" in err
        assert "agents" in err

    def test_broken_symlink_at_config_path_refused(self, tmp_path, tmp_path_factory):
        # A pre-planted (broken) symlink AT a scaffold target must be refused,
        # never followed — the escape target must not be created.
        outside_target = tmp_path_factory.mktemp("outside") / "config.yml"
        vnx_dir = tmp_path / ".vnx"
        vnx_dir.mkdir()
        (vnx_dir / "config.yml").symlink_to(outside_target)

        rc = vnx_init(_args(tmp_path))
        assert rc != 0
        assert not outside_target.exists()

    def test_atomic_write_refuses_symlink_target_directly(self, tmp_path):
        from vnx_cli.commands import init_cmd

        outside = tmp_path / "outside.txt"
        outside.write_text("do-not-touch\n")
        link = tmp_path / "target.txt"
        link.symlink_to(outside)

        with pytest.raises(OSError, match="symlink"):
            init_cmd._atomic_write(link, "payload\n", tmp_path)

        # The symlink target is untouched and the link itself is left in place.
        assert outside.read_text() == "do-not-touch\n"
        assert link.is_symlink()

    def test_atomic_write_refuses_path_outside_root(self, tmp_path, tmp_path_factory):
        from vnx_cli.commands import init_cmd

        outside = tmp_path_factory.mktemp("outside") / "file.txt"
        with pytest.raises(OSError, match="outside project root"):
            init_cmd._atomic_write(outside, "payload\n", tmp_path)
        assert not outside.exists()

    def test_raw_callsites_routed_through_atomic_write(self, tmp_path, monkeypatch):
        # The two remaining raw scaffold writes (agents README /
        # agents CLAUDE.md.template) must go through the atomic helper.
        # .vnx/config.yml is covered by the refusal test above.
        from vnx_cli.commands import init_cmd

        written: list[Path] = []
        orig = init_cmd._atomic_write

        def spy(path, content, root):
            written.append(Path(path))
            return orig(path, content, root)

        monkeypatch.setattr(init_cmd, "_atomic_write", spy)

        rc = vnx_init(_args(tmp_path))
        assert rc == 0

        agents_readme = tmp_path / "agents" / "README.md"
        agents_claude = tmp_path / "agents" / "CLAUDE.md.template"
        assert agents_readme in written
        assert agents_claude in written

        # Content is unchanged from the scaffold constants.
        assert agents_readme.read_text() == init_cmd.AGENTS_README
        assert agents_claude.read_text() == init_cmd.CLAUDE_MD_TEMPLATE

    def test_full_scaffold_no_regression(self, tmp_path):
        # Normal (non-symlink) init still scaffolds every file correctly.
        rc = vnx_init(_args(tmp_path))
        assert rc == 0
        expected_files = [
            ".vnx-project-id",
            ".vnx/config.yml",
            ".vnx-version",
            "agents/README.md",
            "agents/CLAUDE.md.template",
            ".claude/terminals/T0/CLAUDE.md",
            ".claude/settings.json",
            "CLAUDE.md",
            ".gitignore",
            "CODEOWNERS",
            ".vnx-attest/allowed_signers",
            ".vnx-attest/README.md",
            ".github/workflows/attestation-gate.yml",
        ]
        for rel in expected_files:
            assert (tmp_path / rel).is_file(), f"missing scaffold file: {rel}"
        # P8: no inert governance profile file, and no plan file (ADR-047).
        assert not (tmp_path / ".vnx" / "governance_profiles.yaml").exists()
        assert not (tmp_path / "FEATURE_PLAN.md").exists()


class TestVnxInitAttestDelivery:
    """D5a + D5b: attestation trust-root and gate workflow delivery."""

    def test_attest_dir_created(self, tmp_path):
        rc = vnx_init(_args(tmp_path))
        assert rc == 0
        assert (tmp_path / ".vnx-attest").is_dir()

    def test_allowed_signers_scaffold_created(self, tmp_path):
        rc = vnx_init(_args(tmp_path))
        assert rc == 0
        signers = tmp_path / ".vnx-attest" / "allowed_signers"
        assert signers.is_file()
        content = signers.read_text()
        assert "KEY_PROVISIONING.md" in content

    def test_attest_readme_created(self, tmp_path):
        rc = vnx_init(_args(tmp_path))
        assert rc == 0
        readme = tmp_path / ".vnx-attest" / "README.md"
        assert readme.is_file()
        assert "allowed_signers" in readme.read_text()

    def test_no_signing_key_generated(self, tmp_path):
        rc = vnx_init(_args(tmp_path))
        assert rc == 0
        attest_dir = tmp_path / ".vnx-attest"
        for entry in attest_dir.iterdir():
            name = entry.name
            assert not (name.endswith("_sk") or name.endswith("_ed25519")), (
                f"Private key must never be generated by init: {name}"
            )
            assert entry.suffix not in {".pem", ".key"}, (
                f"Private key must never be generated by init: {name}"
            )

    def test_codeowners_has_attest_entries(self, tmp_path):
        rc = vnx_init(_args(tmp_path))
        assert rc == 0
        codeowners = tmp_path / "CODEOWNERS"
        assert codeowners.is_file()
        content = codeowners.read_text()
        assert ".vnx-attest/allowed_signers" in content
        assert ".github/workflows/attestation-gate.yml" in content
        assert ".vnx/governance_enforcement.yaml" in content

    def test_codeowners_no_duplicate_on_reinit(self, tmp_path):
        vnx_init(_args(tmp_path))
        rc = vnx_init(_args(tmp_path, force=True))
        assert rc == 0
        content = (tmp_path / "CODEOWNERS").read_text()
        count = content.count(".vnx-attest/allowed_signers")
        assert count == 1, f"CODEOWNERS entry duplicated: found {count} occurrences"

    def test_codeowners_appended_to_existing(self, tmp_path):
        existing = "# Existing CODEOWNERS\n*.py @dev-team\n"
        (tmp_path / "CODEOWNERS").write_text(existing)
        rc = vnx_init(_args(tmp_path))
        assert rc == 0
        content = (tmp_path / "CODEOWNERS").read_text()
        assert "*.py @dev-team" in content
        assert ".vnx-attest/allowed_signers" in content

    def test_gate_workflow_delivered(self, tmp_path):
        rc = vnx_init(_args(tmp_path))
        assert rc == 0
        workflow = tmp_path / ".github" / "workflows" / "attestation-gate.yml"
        assert workflow.is_file()
        content = workflow.read_text()
        assert "Attestation Gate" in content

    def test_gate_workflow_not_clobbered_on_reinit(self, tmp_path):
        vnx_init(_args(tmp_path))
        workflow = tmp_path / ".github" / "workflows" / "attestation-gate.yml"
        workflow.write_text("# custom workflow content")
        rc = vnx_init(_args(tmp_path, force=True))
        assert rc == 0
        assert workflow.read_text() == "# custom workflow content", (
            "Re-init must not clobber an existing workflow"
        )


class TestGateObligationRunnerInstall:
    """OI-917: gate-obligation-runner launchd plist installation.

    The install function (_install_gate_obligation_runner) is tested directly
    with fake engine roots; integration through vnx_init uses the real engine
    root (which has the plist template) and mocks only Path.home + subprocess.
    """

    PLIST_NAME = "com.vnx.gate-obligation-runner"

    # ------------------------------------------------------------------
    # Direct function tests
    # ------------------------------------------------------------------

    def test_install_writes_plist_and_loads(self, tmp_path, monkeypatch):
        from vnx_cli.commands import init_cmd

        engine_root = tmp_path / "engine"
        make_central_engine(engine_root)
        launchd_dir = engine_root / "scripts" / "launchd"
        launchd_dir.mkdir(parents=True)
        (launchd_dir / f"{self.PLIST_NAME}.plist").write_text(
            '<?xml version="1.0"?><plist><dict>'
            "<key>Label</key><string>com.vnx.gate-obligation-runner</string>"
            "<key>ProgramArguments</key><array>"
            "<string>/bin/bash</string><string>-c</string>"
            "<string>cd ${VNX_HOME} &amp;&amp; exec python3 scripts/gate_obligation_runner.py</string>"
            "</array>"
            "</dict></plist>",
            encoding="utf-8",
        )
        monkeypatch.setattr(
            init_cmd._engine, "engine_root", lambda: engine_root,
        )

        fake_home = tmp_path / "fake-home"
        fake_home.mkdir()
        monkeypatch.setattr(Path, "home", lambda: fake_home)

        launchctl_calls = []
        def fake_run(cmd, **kwargs):
            m = MagicMock()
            m.returncode = 0
            m.stderr = ""
            if cmd == ["launchctl", "list"]:
                m.stdout = f"{self.PLIST_NAME}\n"
            else:
                m.stdout = ""
            launchctl_calls.append(cmd)
            return m

        monkeypatch.setattr(init_cmd.subprocess, "run", fake_run)

        result = init_cmd._install_gate_obligation_runner(
            str(engine_root)
        )
        assert result is True

        # Plist written to fake LaunchAgents dir.
        dest = (
            fake_home / "Library" / "LaunchAgents"
            / f"{self.PLIST_NAME}.plist"
        )
        assert dest.is_file(), (
            f"Plist not written to {dest} — OI-917: runner was never installed"
        )

        content = dest.read_text(encoding="utf-8")
        assert "${VNX_HOME}" not in content, (
            "Placeholder must be substituted with the actual engine root path"
        )
        assert str(engine_root) in content, (
            f"Plist must contain the engine root path {engine_root}"
        )

        # launchctl unload + load + list called.
        cmds = [" ".join(c) for c in launchctl_calls]
        assert any("unload" in c for c in cmds), "launchctl unload not called"
        assert any("load" in c for c in cmds), "launchctl load not called"
        assert any("list" in c for c in cmds), "launchctl list not called"

    def test_install_substitutes_project_id(self, tmp_path, monkeypatch):
        """vnx init must inject the project id into VNX_PROJECT_ID (OI-1253):
        the job identifies its project via the env var, never a store path."""
        from vnx_cli.commands import init_cmd

        engine_root = tmp_path / "engine"
        make_central_engine(engine_root)
        launchd_dir = engine_root / "scripts" / "launchd"
        launchd_dir.mkdir(parents=True)
        (launchd_dir / f"{self.PLIST_NAME}.plist").write_text(
            '<?xml version="1.0"?><plist><dict>'
            "<key>Label</key><string>com.vnx.gate-obligation-runner</string>"
            "<key>EnvironmentVariables</key><dict>"
            "<key>VNX_PROJECT_ID</key><string>${VNX_PROJECT_ID}</string>"
            "</dict></dict></plist>",
            encoding="utf-8",
        )
        monkeypatch.setattr(init_cmd._engine, "engine_root", lambda: engine_root)

        fake_home = tmp_path / "fake-home"
        fake_home.mkdir()
        monkeypatch.setattr(Path, "home", lambda: fake_home)

        def fake_run(cmd, **kwargs):
            m = MagicMock()
            m.returncode = 0
            m.stderr = ""
            m.stdout = f"{self.PLIST_NAME}\n" if cmd == ["launchctl", "list"] else ""
            return m

        monkeypatch.setattr(init_cmd.subprocess, "run", fake_run)

        result = init_cmd._install_gate_obligation_runner(
            str(engine_root), project_id="vnx-dev",
        )
        assert result is True

        dest = fake_home / "Library" / "LaunchAgents" / f"{self.PLIST_NAME}.plist"
        content = dest.read_text(encoding="utf-8")
        assert "${VNX_PROJECT_ID}" not in content, (
            "The VNX_PROJECT_ID placeholder must be substituted at install"
        )
        assert "vnx-dev" in content, "The plist must carry the project id"

    def test_install_returns_false_when_template_missing(self, tmp_path, monkeypatch):
        from vnx_cli.commands import init_cmd

        engine_root = tmp_path / "engine"
        make_central_engine(engine_root)
        # No scripts/launchd/ directory at all.
        monkeypatch.setattr(
            init_cmd._engine, "engine_root", lambda: engine_root,
        )

        result = init_cmd._install_gate_obligation_runner(
            str(engine_root)
        )
        assert result is False, (
            "Must return False when plist template is absent — "
            "non-VNX-orchestration projects should silently skip"
        )

    def test_install_raises_on_template_unreadable(self, tmp_path, monkeypatch):
        from vnx_cli.commands import init_cmd
        import stat

        engine_root = tmp_path / "engine"
        make_central_engine(engine_root)
        launchd_dir = engine_root / "scripts" / "launchd"
        launchd_dir.mkdir(parents=True)
        plist_path = launchd_dir / f"{self.PLIST_NAME}.plist"
        plist_path.write_text("content", encoding="utf-8")
        # Remove read permission.
        plist_path.chmod(0o000)

        monkeypatch.setattr(
            init_cmd._engine, "engine_root", lambda: engine_root,
        )

        # OI-1117: the LaunchAgents guard checks the real Path.home(); mock
        # it to a fake home so the guard does not fire.
        fake_home = tmp_path / "fake-home"
        fake_home.mkdir()
        monkeypatch.setattr(Path, "home", lambda: fake_home)

        # Restore permissions in teardown so tmp_path cleanup works.
        try:
            with pytest.raises((OSError, PermissionError)):
                init_cmd._install_gate_obligation_runner(str(engine_root))
        finally:
            plist_path.chmod(0o644)

    def test_install_raises_on_launchctl_load_failure(self, tmp_path, monkeypatch):
        from vnx_cli.commands import init_cmd

        engine_root = tmp_path / "engine"
        make_central_engine(engine_root)
        launchd_dir = engine_root / "scripts" / "launchd"
        launchd_dir.mkdir(parents=True)
        # Real, parseable plist (not a bare-string placeholder): OI-1510
        # onwards, _install_launchd_agent must plistlib.loads() the resolved
        # content to derive the destination filename from its own Label
        # before it ever reaches the launchctl-load path this test targets.
        (launchd_dir / f"{self.PLIST_NAME}.plist").write_text(
            '<?xml version="1.0"?><plist><dict>'
            f"<key>Label</key><string>{self.PLIST_NAME}</string>"
            "<key>ProgramArguments</key><array>"
            "<string>/bin/bash</string><string>-c</string>"
            "<string>cd ${VNX_HOME} &amp;&amp; exec true</string>"
            "</array>"
            "</dict></plist>",
            encoding="utf-8",
        )
        monkeypatch.setattr(
            init_cmd._engine, "engine_root", lambda: engine_root,
        )

        fake_home = tmp_path / "fake-home"
        fake_home.mkdir()
        monkeypatch.setattr(Path, "home", lambda: fake_home)

        def fake_run(cmd, **kwargs):
            m = MagicMock()
            m.returncode = 0
            m.stderr = ""
            m.stdout = ""
            if "load" in cmd and "unload" not in cmd:
                m.returncode = 1
                m.stderr = "launchctl: service already loaded"
            return m

        monkeypatch.setattr(init_cmd.subprocess, "run", fake_run)

        with pytest.raises(RuntimeError, match="launchctl load failed"):
            init_cmd._install_gate_obligation_runner(str(engine_root))

    def test_install_verify_warns_when_agent_not_in_list(self, tmp_path, monkeypatch, capsys):
        from vnx_cli.commands import init_cmd

        engine_root = tmp_path / "engine"
        make_central_engine(engine_root)
        launchd_dir = engine_root / "scripts" / "launchd"
        launchd_dir.mkdir(parents=True)
        # Real, parseable plist — see the sibling load-failure test above for
        # why a bare placeholder string no longer works post-OI-1510.
        (launchd_dir / f"{self.PLIST_NAME}.plist").write_text(
            '<?xml version="1.0"?><plist><dict>'
            f"<key>Label</key><string>{self.PLIST_NAME}</string>"
            "<key>ProgramArguments</key><array>"
            "<string>/bin/bash</string><string>-c</string>"
            "<string>cd ${VNX_HOME} &amp;&amp; exec true</string>"
            "</array>"
            "</dict></plist>",
            encoding="utf-8",
        )
        monkeypatch.setattr(
            init_cmd._engine, "engine_root", lambda: engine_root,
        )

        fake_home = tmp_path / "fake-home"
        fake_home.mkdir()
        monkeypatch.setattr(Path, "home", lambda: fake_home)

        def fake_run(cmd, **kwargs):
            m = MagicMock()
            m.returncode = 0
            m.stderr = ""
            m.stdout = ""  # launchctl list is empty
            return m

        monkeypatch.setattr(init_cmd.subprocess, "run", fake_run)

        result = init_cmd._install_gate_obligation_runner(
            str(engine_root)
        )
        assert result is True

        out = capsys.readouterr().out
        assert "warning" in out.lower(), (
            "A load that produces no launchctl list entry must warn — OI-895"
        )
        assert self.PLIST_NAME in out

    # ------------------------------------------------------------------
    # Integration: vnx_init calls _install_gate_obligation_runner
    # ------------------------------------------------------------------

    def test_init_installs_runner_when_template_exists(self, tmp_path, monkeypatch):
        """vnx_init in the VNX orchestration repo must install the
        gate-obligation-runner launchd plist (OI-917 core fix).

        Mock engine_root() to a tmp_path-based non-worktree location that
        symlinks the real templates/ and scripts/ trees, so the OI-1117
        worktree guard does not fire while the scaffold still has access
        to all its required templates.
        """
        import os as _os
        from vnx_cli.commands import init_cmd

        real_engine = init_cmd._engine.engine_root()
        fake_engine_root = tmp_path / "fake-vnx-engine"
        make_central_engine(fake_engine_root)
        for d in ("templates", "scripts", "schemas"):
            _os.symlink(real_engine / d, fake_engine_root / d, target_is_directory=True)
        monkeypatch.setattr(
            init_cmd._engine, "engine_root", lambda: fake_engine_root,
        )

        fake_home = tmp_path / "fake-home"
        fake_home.mkdir()
        monkeypatch.setattr(Path, "home", lambda: fake_home)

        launchctl_calls = []
        def fake_run(cmd, **kwargs):
            m = MagicMock()
            m.returncode = 0
            m.stderr = ""
            if cmd == ["launchctl", "list"]:
                m.stdout = f"{self.PLIST_NAME}\n"
            else:
                m.stdout = ""
            launchctl_calls.append(cmd)
            return m

        monkeypatch.setattr(
            "vnx_cli.commands.init_cmd.subprocess.run",
            fake_run,
        )

        rc = vnx_init(_args(tmp_path / "project"))
        assert rc == 0

        # Plist written to fake LaunchAgents dir, filename derived from the
        # RESOLVED (project-scoped) Label — OI-1510: two projects installing
        # this same template must never land on the same destination file.
        project_id = init_cmd._engine.derive_project_id(tmp_path / "project")
        dest = (
            fake_home / "Library" / "LaunchAgents"
            / f"{self.PLIST_NAME}.{project_id}.plist"
        )
        assert dest.is_file(), (
            f"vnx init must install {self.PLIST_NAME}.{project_id}.plist — "
            "OI-917/OI-1510: the runner was never installed under its "
            "project-scoped Label"
        )

        content = dest.read_text(encoding="utf-8")
        assert "${VNX_HOME}" not in content, (
            "Placeholder must be substituted"
        )

        cmds = [" ".join(c) for c in launchctl_calls]
        assert any("unload" in c for c in cmds), "launchctl unload not called"
        assert any("load" in c for c in cmds), "launchctl load not called"

    def test_init_continues_on_launchctl_failure(self, tmp_path, monkeypatch, capsys):
        """If launchctl load fails, vnx_init must print a warning and
        continue — the scaffold is still valid."""
        import os as _os
        from vnx_cli.commands import init_cmd

        # OI-1117: mock engine_root() to a non-worktree location via symlinks.
        real_engine = init_cmd._engine.engine_root()
        fake_engine_root = tmp_path / "fake-vnx-engine"
        make_central_engine(fake_engine_root)
        for d in ("templates", "scripts", "schemas"):
            _os.symlink(real_engine / d, fake_engine_root / d, target_is_directory=True)
        monkeypatch.setattr(
            init_cmd._engine, "engine_root", lambda: fake_engine_root,
        )

        fake_home = tmp_path / "fake-home"
        fake_home.mkdir()
        monkeypatch.setattr(Path, "home", lambda: fake_home)

        def fake_run(cmd, **kwargs):
            m = MagicMock()
            if "load" in cmd and "unload" not in cmd:
                m.returncode = 1
                m.stderr = "launchctl: service already loaded"
                m.stdout = ""
            else:
                m.returncode = 0
                m.stderr = ""
                m.stdout = "com.vnx.gate-obligation-runner\n" if cmd == ["launchctl", "list"] else ""
            return m

        monkeypatch.setattr(
            "vnx_cli.commands.init_cmd.subprocess.run",
            fake_run,
        )

        rc = vnx_init(_args(tmp_path / "project"))
        assert rc == 0, (
            "launchctl failure must not abort init"
        )
        out = capsys.readouterr().out
        assert "warning" in out.lower()
        assert "gate-obligation-runner" in out


# ---------------------------------------------------------------------------
# OI-1055: init→doctor no-divergence invariant
# ---------------------------------------------------------------------------

class TestInitDoctorDataDirConsistency:
    """vnx init and vnx doctor must agree on the data-dir resolution.

    OI-1055: init wrote state to ~/.local/share/vnx/<id> (the old XDG
    default) while resolve_central_data_dir and the data-dir guard expect
    ~/.vnx-data/<id>. After the fix, both resolve to the single canonical
    central dir, so a fresh init→doctor round-trip must emit zero
    VNXDataDirMismatchWarning warnings.
    """

    def test_init_then_doctor_no_mismatch_warning(
        self, tmp_path, tmp_path_factory, monkeypatch
    ):
        """vnx init followed by vnx doctor must not warn about data-dir mismatch."""
        import warnings
        from vnx_cli.commands.doctor import vnx_doctor
        from data_dir_guard import VNXDataDirMismatchWarning

        # Isolate HOME so the test never touches the real ~/.vnx-data/.
        fake_home = tmp_path_factory.mktemp("home")
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

        # This test is about the data-dir mismatch warning, not about launchd.
        # Without this stub vnx_init would run the real `launchctl unload/load -w`
        # (OI-1891: it loaded com.vnx.*.project0 on the operator's Mac and
        # replaced the operator's com.vnx.ledger-health).
        from vnx_cli.commands import init_cmd
        monkeypatch.setattr(init_cmd, "_install_launchd_agent", lambda *a, **k: False)

        # Clean env: let the resolver's default branch drive the result.
        for key in (
            "VNX_DATA_DIR", "VNX_DATA_DIR_EXPLICIT",
            "VNX_DATA_HOME", "XDG_DATA_HOME",
            "VNX_STATE_DIR", "VNX_PROJECT_ID",
        ):
            monkeypatch.delenv(key, raising=False)

        # vnx doctor also resolves the checkout's own project (config autowire).
        # Give it a central store, as on a real machine; without one a .vnx-data
        # left in the checkout wins and the guard warns about that project.
        import vnx_paths
        checkout_project_id = vnx_paths.resolve_project_id()
        assert checkout_project_id, "the checkout must resolve a project_id"
        (fake_home / ".vnx-data" / checkout_project_id).mkdir(parents=True)

        # vnx init with default resolution — state lands at
        # fake_home/.vnx-data/<project_id> (the canonical central dir).
        project_dir = tmp_path_factory.mktemp("project")
        rc = vnx_init(_args(project_dir))
        assert rc == 0, "vnx init must succeed"

        # Isolate the launchd-agents check (golf C, C3) from this test's own
        # concern (data-dir mismatch warnings): report all required jobs as
        # loaded for whatever project_id vnx_init resolved. Without this, a
        # worktree test run — where the OI-1117 guard always skips the real
        # launchd install — would FAIL doctor for a reason unrelated to what
        # this test actually verifies.
        from vnx_cli import _engine as _launchd_engine
        launchd_engine_root = _launchd_engine.ensure_engine_on_path()
        launchd_dir = Path(launchd_engine_root) / "scripts" / "launchd"
        sys.path.insert(0, str(launchd_dir))
        import launchd_project_scope as _lps
        resolved_project_id = _launchd_engine.read_marker_project_id(project_dir)
        monkeypatch.setattr(
            _lps,
            "_run_real_launchctl_list",
            lambda: (
                "PID\tStatus\tLabel\n"
                f"-\t0\tcom.vnx.gate-obligation-runner.{resolved_project_id}\n"
                f"-\t0\tcom.vnx.receipt-processor.{resolved_project_id}\n"
                f"-\t0\tcom.vnx.cleanup-reviewed-worktrees.{resolved_project_id}\n"
                f"-\t0\tcom.vnx.ledger-health.{resolved_project_id}\n"
                f"-\t0\tcom.vnx.daily-metrics.{resolved_project_id}\n"
            ),
        )

        # vnx doctor — must complete without VNXDataDirMismatchWarning.
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            drc = vnx_doctor(argparse.Namespace(
                project_dir=str(project_dir),
                json=False,
                strict=False,
            ))
        assert drc == 0, "vnx doctor must exit 0"

        mismatch_warnings = [
            w for w in caught
            if issubclass(w.category, VNXDataDirMismatchWarning)
        ]
        assert len(mismatch_warnings) == 0, (
            f"vnx doctor must not warn about data-dir mismatch after vnx init; "
            f"got {len(mismatch_warnings)}: "
            f"{[str(w.message) for w in mismatch_warnings]}"
        )

        # Also verify: the data dir init reported must be the central dir.
        version_pin = project_dir / ".vnx-version"
        assert version_pin.is_file(), "init must write .vnx-version"
        marker = project_dir / ".vnx-project-id"
        assert marker.is_file(), "init must write .vnx-project-id"
        pid = marker.read_text(encoding="utf-8").splitlines()[0].strip()
        central = fake_home / ".vnx-data" / pid
        assert central.is_dir(), (
            f"init must create state at canonical central dir {central}"
        )
