#!/usr/bin/env python3
"""test_provider_spawn_env_scrub.py — OI-1619 regression.

kimi_spawn.py, codex_spawn.py, and gemini_spawn.py each Popen a real worker CLI
directly (no SubprocessAdapter to route through — that's the claude lane's job,
covered separately by test_spawn_scrub_env_keys_contract.py). All three built their
child env as ``{**os.environ, **(extra_env or {})}`` with ZERO scrubbing: any secret
present in the parent process (``VNX_SMTP_PASS`` measured present in-process, same
finding class as the claude-lane gap fixed 2026-09-03) crossed straight into the
kimi/codex/gemini subprocess. Unlike litellm_spawn.py (which already had its own,
narrower ``_scrubbed_env()`` — ANTHROPIC_API_KEY + CLAUDE_CODE_OAUTH_TOKEN only), these
three had no scrub call of any kind.

The fix: ``env_scrub_patterns.scrub_env()`` (a small fnmatch-based free function
mirroring SubprocessAdapter.deliver()'s inline scrub loop, for callers that Popen
directly and have no SubprocessAdapter to route through) applied with
``DEFAULT_SCRUB_KEY_PATTERNS`` at the one place each of the three files builds its
Popen env.

Each test below drives the real top-level spawn_*() entry point end-to-end (not an
internal helper) with ``subprocess.Popen`` faked to capture the ``env=`` kwarg and then
raise ``FileNotFoundError`` — the same "binary not found" path every one of these three
functions already handles as a clean, immediate return (returncode=127), so the test
never needs to fake the streaming/drain machinery downstream. This proves the actual
GEDRAG (a secret demonstrably not reaching the child env), not a string or line number.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts" / "lib"))
sys.path.insert(0, str(Path(__file__).parent))

import actor_class  # noqa: E402
import test_glm_harness_spawn_credential_scrub as harness_capture  # noqa: E402

from env_scrub_patterns import DEFAULT_SCRUB_KEY_PATTERNS  # noqa: E402
from provider_spawns import codex_spawn as cs  # noqa: E402
from provider_spawns import deepseek_harness_spawn as ds  # noqa: E402
from provider_spawns import gemini_spawn as gs  # noqa: E402
from provider_spawns import kimi_spawn as ks  # noqa: E402
from subprocess_adapter import _child_env  # noqa: E402
from subprocess_dispatch_internals.delivery import _scrub_keys  # noqa: E402
from test_session_reconcile_interval import Tree  # noqa: E402

_FAKE_SMTP_PASS = "fake-test-smtp-secret-not-real"
_FAKE_WORKER_TOKEN = "fake-test-worker-token-not-real"
_T0_SHELL = {"CLAUDE_ROLE": "orchestrator", "VNX_TERMINAL": "T0", "VNX_TERMINAL_ID": "T0"}


def _leaked_secrets_env(tmp_path: Path) -> dict:
    """A fabricated (never-real) parent env carrying two secret shapes:
    an exact literal name (``VNX_SMTP_PASS``, listed explicitly in
    DEFAULT_SCRUB_KEY_PATTERNS) and a glob-matched name (``*_TOKEN``). ``PATH`` is a
    benign var that must survive the scrub — an over-eager scrub is as much a defect
    as an absent one.
    """
    return {
        "HOME": str(tmp_path),  # clear=True must not restore the operator's config.
        "VNX_SMTP_PASS": _FAKE_SMTP_PASS,
        "SOME_SERVICE_TOKEN": _FAKE_WORKER_TOKEN,
        "PATH": "/usr/bin",
        "VNX_STATE_DIR": str(tmp_path / "state"),  # clear=True drops the isolation of the suite
        "VNX_DATA_DIR": str(tmp_path / "data"),  # the kimi policy record is written under this one
        "VNX_DATA_DIR_EXPLICIT": "1",
        **_T0_SHELL,  # the firing shell is a T0 (OI-3815)
    }


def _capture_env_via_not_found_popen(captured: dict):
    """A fake Popen that records the env= kwarg then raises FileNotFoundError —
    the "binary not found" path every one of the three spawn functions already
    handles as an immediate, clean return, so the caller never touches the
    streaming/drain machinery that follows a real Popen success.
    """
    def _fake_popen(cmd, **kwargs):
        captured["env"] = kwargs.get("env")
        raise FileNotFoundError("fake binary intentionally absent for this test")
    return _fake_popen


class TestKimiSpawnEnvScrub:
    def test_leaked_secrets_absent_from_final_popen_env(self, tmp_path):
        captured: dict = {}
        with patch.dict("os.environ", _leaked_secrets_env(tmp_path), clear=True), \
                patch("provider_spawns.kimi_spawn.subprocess.Popen", _capture_env_via_not_found_popen(captured)):
            result = ks.spawn_kimi(prompt="test", dispatch_id="d-scrub-kimi", terminal_id="T1")

        assert result.returncode == 127, "expected the fake-missing-binary path"
        env = captured.get("env")
        assert env is not None, "Popen must receive an explicit env dict"
        assert "VNX_SMTP_PASS" not in env
        assert "SOME_SERVICE_TOKEN" not in env
        assert env.get("PATH") == "/usr/bin"
        assert actor_class.derive(env, isatty=False) != actor_class.T0


class TestCodexSpawnEnvScrub:
    def test_leaked_secrets_absent_from_final_popen_env(self, tmp_path):
        captured: dict = {}
        with patch.dict("os.environ", _leaked_secrets_env(tmp_path), clear=True), \
                patch("provider_spawns.codex_spawn.subprocess.Popen", _capture_env_via_not_found_popen(captured)):
            result = cs.spawn_codex(
                prompt="test", model=None, dispatch_id="d-scrub-codex", terminal_id="T1",
            )

        assert result.returncode == 127, "expected the fake-missing-binary path"
        env = captured.get("env")
        assert env is not None, "Popen must receive an explicit env dict"
        assert "VNX_SMTP_PASS" not in env
        assert "SOME_SERVICE_TOKEN" not in env
        assert env.get("PATH") == "/usr/bin"
        assert actor_class.derive(env, isatty=False) != actor_class.T0


class TestGeminiSpawnEnvScrub:
    def test_leaked_secrets_absent_from_final_popen_env(self, tmp_path):
        captured: dict = {}
        with patch.dict("os.environ", _leaked_secrets_env(tmp_path), clear=True), \
                patch("provider_spawns.gemini_spawn.subprocess.Popen", _capture_env_via_not_found_popen(captured)):
            result = gs.spawn_gemini(
                prompt="test", model="gemini-2.5-pro", dispatch_id="d-scrub-gemini", terminal_id="T1",
            )

        assert result.returncode == 127, "expected the fake-missing-binary path"
        env = captured.get("env")
        assert env is not None, "Popen must receive an explicit env dict"
        assert "VNX_SMTP_PASS" not in env
        assert "SOME_SERVICE_TOKEN" not in env
        assert env.get("PATH") == "/usr/bin"
        assert actor_class.derive(env, isatty=False) != actor_class.T0


def _claude_child(extra: dict) -> dict:
    """The env the claude lane builds from a T0 shell, with the patterns the envelope passes."""
    parent = {**_T0_SHELL, **extra}
    with patch.dict("os.environ", parent, clear=True):
        return _child_env("d-scrub-claude", None, DEFAULT_SCRUB_KEY_PATTERNS)


class TestClaudeLaneIdentity:
    def test_builder_of_a_t0_shell_is_a_worker(self, tmp_path):
        child = _claude_child({"HOME": str(tmp_path), "PATH": "/usr/bin"})
        assert actor_class.derive(child, isatty=False) == actor_class.WORKER
        assert child["VNX_CURRENT_DISPATCH_ID"] == "d-scrub-claude"

    @pytest.mark.parametrize("terminal, expected", [("T0", actor_class.T0), ("T1", actor_class.WORKER)])
    def test_terminal_pinned_lane_keeps_the_class_of_a_t0_only(self, terminal, expected):
        with patch.dict("os.environ", _T0_SHELL, clear=True):
            child = _child_env("d-scrub-pinned", None, _scrub_keys(terminal))
        assert actor_class.derive(child, isatty=False) == expected

    def test_reconcile_hook_starts_nothing_for_that_builder(self, tmp_path):
        tree = Tree(tmp_path)
        (tree.root / "exit_code").write_text("0")
        child = _claude_child({
            "HOME": str(tmp_path), "PATH": f"{tree.root / 'bin'}{os.pathsep}{os.environ['PATH']}",
            "VNX_STATE_DIR": str(tree.root / ".vnx-data" / "state"),
        })
        done = subprocess.run(
            ["bash", str(tree.root / "scripts" / "hooks" / "session_reconcile_autoclose.sh")],
            cwd=tree.root, env=child, input="", text=True, capture_output=True, timeout=60,
        )
        assert (done.returncode, done.stderr) == (
            0, "[vnx] session_reconcile_autoclose: skipped: worker session d-scrub-claude\n")
        assert tree.runs() == 0


def _harness_child(lane_name: str, parent: dict) -> dict:
    """The env the real harness code hands its child when the parent is ``parent``."""
    with patch.dict("os.environ", parent, clear=True):
        if lane_name == "direct":
            return ds.build_harness_child_env(parent["DEEPSEEK_API_KEY"])
        lane = harness_capture.gh if lane_name == "glm" else ds
        return harness_capture.TestFinalPopenEnvScrub()._run_spawn({}, lane=lane)


@pytest.mark.parametrize("lane_name", ["deepseek", "glm", "direct"])
def test_harness_child_of_a_t0_shell_drops_identity_and_credentials_only(lane_name, tmp_path):
    parent = {
        **_leaked_secrets_env(tmp_path),
        "DEEPSEEK_API_KEY": "fake-test-deepseek-not-real",
        "ANTHROPIC_API_KEY": "fake-test-anthropic-not-real",
        "CLAUDE_CODE_OAUTH_TOKEN": "fake-test-oauth-not-real",
    }
    child = _harness_child(lane_name, parent)

    assert actor_class.derive(child, isatty=False) != actor_class.T0
    assert not set(_T0_SHELL) & set(child)
    assert "ANTHROPIC_API_KEY" not in child
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in child
    assert child["ANTHROPIC_BASE_URL"]
    assert child["ANTHROPIC_AUTH_TOKEN"]
    assert child["SOME_SERVICE_TOKEN"] == _FAKE_WORKER_TOKEN


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
