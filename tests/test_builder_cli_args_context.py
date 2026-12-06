"""Headless claude builders load no auto-memory index and no skill listing (CD-7).

spawn_claude is patched; no process starts.
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))

from envelope_adapters_claude import ClaudeSubprocessAdapter
from envelope_types import EnvelopeSpec

FLAG = "--disable-slash-commands"
SOURCES = "VNX_BUILDER_SETTING_SOURCES"


class _Ok:
    returncode = 0
    error = None
    timed_out = False
    stopped_early = False
    completion_text = "done"
    session_id = "s"
    token_usage = {"input_tokens": 1, "output_tokens": 1}
    model = None


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    for name in (SOURCES, "VNX_OVERRIDE_BUILDER_SETTING_SOURCES", "VNX_AGENT_LAYOUT"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "home").mkdir()
    (tmp_path / "cfg").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))


def _kwargs(tmp_path: Path) -> dict:
    spec = EnvelopeSpec(
        dispatch_id="dlv-ctx", terminal_id="T1", provider="claude", model="sonnet",
        instruction="x", role="backend-developer", pr_id=None,
        state_dir=tmp_path / "state", data_dir=tmp_path / "data", deadline_seconds=900,
    )
    with patch("provider_spawns.claude_spawn.spawn_claude", return_value=_Ok()) as m, \
            patch("envelope_adapters_claude._materialize_shadow_skills"):
        ClaudeSubprocessAdapter().run(spec)
    return m.call_args.kwargs


def test_flag_with_default_sources(tmp_path):
    args = _kwargs(tmp_path)["extra_cli_args"]
    assert FLAG in args
    assert args[:2] == ["--setting-sources", "project,local"] and "--settings" in args


def test_flag_with_all_levels_on(tmp_path, monkeypatch):
    monkeypatch.setenv(SOURCES, "user,project,local")
    assert _kwargs(tmp_path)["extra_cli_args"] == [FLAG]


def test_setting_args_unchanged_by_flag(tmp_path):
    args = _kwargs(tmp_path)["extra_cli_args"]
    assert args[0] == "--setting-sources"
    assert args.index(FLAG) > args.index("--settings")


@pytest.mark.parametrize("mode,present", [("on", False), ("shadow", True), ("off", True), ("bogus", True)])
def test_flag_follows_layout_mode(tmp_path, monkeypatch, mode, present):
    monkeypatch.setenv("VNX_AGENT_LAYOUT", mode)
    assert (FLAG in _kwargs(tmp_path)["extra_cli_args"]) is present


def test_unreadable_layout_mode_adds_flag(tmp_path):
    with patch("agent_layout.layout_mode", side_effect=RuntimeError("boom")):
        assert FLAG in _kwargs(tmp_path)["extra_cli_args"]


def test_layout_on_with_all_levels_passes_no_cli_args(tmp_path, monkeypatch):
    monkeypatch.setenv("VNX_AGENT_LAYOUT", "on")
    monkeypatch.setenv(SOURCES, "user,project,local")
    assert _kwargs(tmp_path)["extra_cli_args"] is None


@pytest.mark.parametrize("sources", [None, "user,project,local"])
def test_auto_memory_disabled_in_env(tmp_path, monkeypatch, sources):
    if sources:
        monkeypatch.setenv(SOURCES, sources)
    assert _kwargs(tmp_path)["extra_env"]["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"


def test_scrub_patterns_keep_auto_memory_switch():
    from env_scrub_patterns import DEFAULT_SCRUB_KEY_PATTERNS, scrub_env

    out = scrub_env({"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}, DEFAULT_SCRUB_KEY_PATTERNS)
    assert out == {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}
