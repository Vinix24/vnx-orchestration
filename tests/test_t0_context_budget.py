"""tests/test_t0_context_budget.py — the T0 context measurement (dispatch 20260925-t0-context-rotation-enforced).

The measurement reads the LAST real assistant usage block of a session transcript and sums
input + cache_read + cache_creation. Sidechain and <synthetic> entries are skipped; an empty
or unreadable transcript is None, never 0 and never an exception. A `compact_boundary` newer
than that block measures its `compactMetadata.postTokens`, a lower bound (OI-2072).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts" / "lib"))

import guard_install
import t0_context_budget as budget


def _assistant(inp: int, read: int, create: int, *, model: str = "claude-opus-5-5",
               sidechain: bool = False) -> dict:
    return {
        "type": "assistant",
        "isSidechain": sidechain,
        "message": {
            "model": model,
            "role": "assistant",
            "usage": {
                "input_tokens": inp,
                "cache_read_input_tokens": read,
                "cache_creation_input_tokens": create,
                "output_tokens": 999,
            },
        },
    }


def _write(path: Path, entries: list, trailer: str = "") -> Path:
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n" + trailer, encoding="utf-8")
    return path


def test_sums_the_last_assistant_usage_block(tmp_path):
    transcript = _write(tmp_path / "t.jsonl", [
        {"type": "user", "message": {"role": "user", "content": "hi"}},
        _assistant(10, 100_000, 5_000),
        {"type": "user", "message": {"role": "user", "content": "more"}},
        _assistant(361, 420_000, 6_000),
        {"type": "system", "subtype": "turn_duration"},
    ])
    assert budget.context_tokens(transcript) == 361 + 420_000 + 6_000


def test_output_tokens_are_not_counted(tmp_path):
    transcript = _write(tmp_path / "t.jsonl", [_assistant(1, 2, 3)])
    assert budget.context_tokens(transcript) == 6


def test_skips_sidechain_and_synthetic_entries(tmp_path):
    transcript = _write(tmp_path / "t.jsonl", [
        _assistant(0, 450_000, 0),
        _assistant(0, 900_000, 0, sidechain=True),
        _assistant(0, 0, 0, model="<synthetic>"),
    ])
    assert budget.context_tokens(transcript) == 450_000


def test_skips_a_broken_trailing_line(tmp_path):
    transcript = _write(tmp_path / "t.jsonl", [_assistant(5, 500_000, 0)], trailer='{"type": "assist')
    assert budget.context_tokens(transcript) == 500_005


def test_reads_across_block_boundaries(tmp_path):
    filler = {"type": "user", "message": {"role": "user", "content": "x" * 5000}}
    entries = [_assistant(7, 123_456, 0)] + [filler] * 40  # ~200 KB after the usage line
    transcript = _write(tmp_path / "t.jsonl", entries)
    assert transcript.stat().st_size > 3 * budget._BLOCK_SIZE
    assert budget.context_tokens(transcript) == 123_463


# ── after a compaction (OI-2072) ────────────────────────────────────────────

_ABSENT = object()


def _boundary(post_tokens=_ABSENT, *, sidechain: bool = False) -> dict:
    """A `compact_boundary` entry as Claude Code writes it (shape seen in local transcripts)."""
    meta = {"trigger": "auto", "preTokens": 600_000, "durationMs": 48_451}
    if post_tokens is not _ABSENT:
        meta["postTokens"] = post_tokens
    return {"type": "system", "subtype": "compact_boundary", "isSidechain": sidechain,
            "isMeta": False, "level": "info", "compactMetadata": meta}


def test_a_compaction_after_the_last_request_measures_post_tokens(tmp_path):
    transcript = _write(tmp_path / "t.jsonl", [
        _assistant(0, 600_000, 0),
        _boundary(89_369),
        {"type": "user", "message": {"role": "user", "content": "This session is being continued"}},
    ])
    assert budget.context_tokens(transcript) == 89_369
    measurement = budget.measure(transcript)
    assert measurement.source == budget.SOURCE_COMPACT_BOUNDARY
    assert measurement.lower_bound is True


@pytest.mark.parametrize("post_tokens", [_ABSENT, None, "89369", True, -1, 1.5])
def test_a_compaction_without_an_integer_post_tokens_is_unknown(tmp_path, post_tokens):
    transcript = _write(tmp_path / "t.jsonl", [_assistant(0, 600_000, 0), _boundary(post_tokens)])
    assert budget.context_tokens(transcript) is None
    assert budget.measure(transcript) == budget.Measurement(None, None)


def test_the_first_request_after_a_compaction_wins(tmp_path):
    """Measured on 58c0cf29: boundary 21,789, first real request after it 123,227."""
    transcript = _write(tmp_path / "t.jsonl", [
        _assistant(0, 600_000, 0), _boundary(21_789), _assistant(3, 123_224, 0)])
    assert budget.context_tokens(transcript) == 123_227
    measurement = budget.measure(transcript)
    assert measurement.source == budget.SOURCE_USAGE
    assert measurement.lower_bound is False


def test_a_sidechain_compaction_is_not_the_sessions(tmp_path):
    transcript = _write(tmp_path / "t.jsonl", [_assistant(0, 450_000, 0),
                                               _boundary(10_000, sidechain=True)])
    assert budget.context_tokens(transcript) == 450_000


def test_only_the_newest_compaction_counts(tmp_path):
    transcript = _write(tmp_path / "t.jsonl", [
        _boundary(30_000), _assistant(0, 700_000, 0), _boundary(40_000)])
    assert budget.context_tokens(transcript) == 40_000


def _cli(capsys, transcript) -> dict:
    assert budget.main([str(transcript)]) == 0
    return json.loads(capsys.readouterr().out)


def test_the_cli_marks_post_tokens_as_a_lower_bound(tmp_path, capsys):
    out = _cli(capsys, _write(tmp_path / "t.jsonl", [_assistant(0, 600_000, 0), _boundary(89_369)]))
    assert out["tokens"] == 89_369
    assert out.get("lower_bound") is True
    assert out.get("source") == "compact_boundary"
    assert "lower bound" in out.get("note", "")


def test_the_cli_reports_a_request_as_exact(tmp_path, capsys):
    out = _cli(capsys, _write(tmp_path / "t.jsonl", [_assistant(1, 2, 3)]))
    assert (out["tokens"], out["source"], out["lower_bound"]) == (6, "usage", False)
    assert "note" not in out


def test_the_cli_reports_unknown(tmp_path, capsys):
    out = _cli(capsys, tmp_path / "absent.jsonl")
    assert (out["tokens"], out["source"], out["lower_bound"], out["level"]) == (
        None, None, False, budget.LEVEL_OK)


@pytest.mark.parametrize("content", ["", "\n\n", "not json\n{also not\n",
                                     json.dumps({"type": "user"}) + "\n"])
def test_unmeasurable_transcript_is_none(tmp_path, content):
    path = tmp_path / "t.jsonl"
    path.write_text(content, encoding="utf-8")
    assert budget.context_tokens(path) is None


def test_missing_or_empty_path_is_none(tmp_path):
    assert budget.context_tokens(tmp_path / "absent.jsonl") is None
    assert budget.context_tokens("") is None
    assert budget.context_tokens(None) is None


def test_thresholds_default_from_the_registry(monkeypatch):
    for key in (budget.WARN_KEY, budget.FORCE_KEY, budget.HARD_KEY):
        monkeypatch.delenv(key, raising=False)
        monkeypatch.delenv("VNX_OVERRIDE_" + key[len("VNX_"):], raising=False)
    assert budget.thresholds() == budget.Thresholds(400_000, 500_000, 600_000)


def test_thresholds_follow_env_and_reject_garbage(monkeypatch, capsys):
    monkeypatch.setenv(budget.WARN_KEY, "1000")
    monkeypatch.setenv(budget.FORCE_KEY, "not-a-number")
    monkeypatch.setenv(budget.HARD_KEY, "-5")
    th = budget.thresholds()
    assert th == budget.Thresholds(1000, 500_000, 600_000)
    assert "VNX_T0_ROTATE_FORCE_TOKENS" in capsys.readouterr().err


def test_registry_carries_the_three_keys_with_their_defaults():
    import config_registry

    for key, default in ((budget.WARN_KEY, "400000"), (budget.FORCE_KEY, "500000"),
                         (budget.HARD_KEY, "600000")):
        entry = config_registry.CONFIG_REGISTRY[key]
        assert entry.default == default
        assert entry.subsystem == "t0-context-rotation"
    assert config_registry.canonical_flags()["t0-context-rotation"] == budget.FORCE_KEY


@pytest.mark.parametrize("tokens,expected", [
    (None, budget.LEVEL_OK), (0, budget.LEVEL_OK), (399_999, budget.LEVEL_OK),
    (400_000, budget.LEVEL_WARN), (499_999, budget.LEVEL_WARN),
    (500_000, budget.LEVEL_FORCE), (599_999, budget.LEVEL_FORCE),
    (600_000, budget.LEVEL_HARD), (2_000_000, budget.LEVEL_HARD),
])
def test_level_bands(tokens, expected):
    assert budget.level(tokens, budget.Thresholds(400_000, 500_000, 600_000)) == expected


# ── auto-compact window (dispatch fix-20261202-t0-autocompact-window) ───────────────────────────


@pytest.fixture(autouse=True)
def account_home(tmp_path, monkeypatch):
    home = tmp_path / "account-home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    return home


LOW = '{"autoCompactWindow":400000}'
TODAY = '{"autoCompactWindow":700000,"idleCompaction":false}'
BANDS = budget.Thresholds(400_000, 500_000, 600_000)


def _account(folder: Path, **group) -> None:
    folder.mkdir(parents=True)
    group = {"hooks": [guard_install.guard_hook()], **group}
    (folder / "settings.json").write_text(json.dumps({"hooks": {"PreCompact": [group]}}))


@pytest.mark.parametrize("config_dir", [None, "", "b"])
@pytest.mark.parametrize("entry_in", [".claude", "b", None])
def test_the_low_window_needs_the_entry_in_the_account_of_the_session(
        account_home, monkeypatch, capsys, entry_in, config_dir):
    if entry_in:
        _account(account_home / entry_in)
    if config_dir is not None:
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", config_dir and str(account_home / config_dir))
    account = config_dir or ".claude"
    low = entry_in == account
    assert budget.claude_settings(BANDS) == (LOW if low else TODAY)
    missing = f"t0_context_budget: no PreCompact entry in {account_home / account / 'settings.json'}\n"
    assert capsys.readouterr().err == ("" if low else missing)
    assert budget.compact_window(BANDS) == (400_000 if low else 700_000)


@pytest.mark.parametrize("group,low", [
    ({"matcher": ""}, True), ({"matcher": "*"}, True), ({"matcher": None}, True),
    ({"matcher": "manual"}, False), ({"matcher": "auto"}, False),
    ({"hooks": [{"type": "command", "command": "somebody-else.sh"}]}, False),
])
def test_only_our_entry_for_every_compaction_counts(account_home, group, low):
    _account(account_home / ".claude", **group)
    assert budget.claude_settings(BANDS) == (LOW if low else TODAY)


@pytest.mark.parametrize("content", [
    "", "{damaged", "[]", '{"hooks": []}', '{"hooks": {"PreCompact": null}}', None, "disabled"])
def test_settings_that_do_not_answer_the_question_give_the_answer_of_today(account_home, capsys, content):
    path = account_home / ".claude" / "settings.json"
    if content is None:
        path.mkdir(parents=True)
    else:
        _account(path.parent)
        disabled = json.dumps({**json.loads(path.read_text()), "disableAllHooks": True})
        path.write_text(disabled if content == "disabled" else content)
    assert budget.claude_settings(BANDS) == TODAY
    err = capsys.readouterr().err
    assert "PreCompact entry unknown: " in err and "no PreCompact entry in" not in err


def test_a_relative_config_dir_is_not_guessed(account_home, monkeypatch, capsys):
    _account(account_home / "acc")
    monkeypatch.chdir(account_home)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "acc")  # the session starts in another folder
    assert budget.claude_settings(BANDS) == TODAY and "not an absolute path" in capsys.readouterr().err


def test_compact_window_is_hard_plus_the_margin():
    th = budget.Thresholds(warn=400_000, force=500_000, hard=600_000)
    assert budget.compact_window(th) == 700_000 == th.hard + budget.COMPACT_MARGIN_TOKENS


def test_compact_window_follows_a_changed_hard_band(monkeypatch):
    monkeypatch.setenv(budget.HARD_KEY, "650000")
    assert budget.compact_window(budget.thresholds()) == 750_000


def test_the_cli_prints_the_compact_window(monkeypatch, capsys):
    monkeypatch.delenv(budget.HARD_KEY, raising=False)
    assert budget.main(["--compact-window"]) == 0
    assert capsys.readouterr().out.strip() == "700000"


def test_the_cli_prints_the_claude_settings_on_one_line(monkeypatch, capsys):
    monkeypatch.setenv(budget.HARD_KEY, "650000")
    assert budget.main(["--claude-settings"]) == 0
    assert capsys.readouterr().out == '{"autoCompactWindow":750000,"idleCompaction":false}\n'
