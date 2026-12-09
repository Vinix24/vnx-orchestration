#!/usr/bin/env python3
"""tests/test_prompt_assembler.py — Unit tests for PromptAssembler (F58-PR3).

Tests the 3-layer user message architecture:
  Layer 1 — base_worker.md (universal rules, billing safety)
  Layer 2 — roles/<role>.md (per-role capabilities and permissions)
  Layer 3 — dispatch payload (instruction + enrichments)
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

# Ensure scripts/lib is on the path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "lib"))

from prompt_assembler import AssembledPrompt, PromptAssembler, format_for_provider


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture()
def assembler() -> PromptAssembler:
    return PromptAssembler()


@pytest.fixture()
def basic_instruction() -> str:
    return "Fix the bug in scripts/lib/foo.py where the parser fails on empty input."


# ---------------------------------------------------------------------------
# test_assemble_backend_developer
# ---------------------------------------------------------------------------

def test_assemble_backend_developer(assembler: PromptAssembler, basic_instruction: str) -> None:
    """Layer 2 must contain backend-developer role text."""
    prompt = assembler.assemble(
        dispatch_metadata={"role": "backend-developer", "terminal": "T1"},
        instruction=basic_instruction,
    )

    assert isinstance(prompt, AssembledPrompt)
    assert "backend" in prompt.context.lower() or "backend-developer" in prompt.context.lower()
    assert prompt.metadata["role"] == "backend-developer"
    assert "layer2_chars" in prompt.metadata
    assert prompt.metadata["layer2_chars"] > 0


# ---------------------------------------------------------------------------
# test_assemble_test_engineer
# ---------------------------------------------------------------------------

def test_assemble_test_engineer(assembler: PromptAssembler, basic_instruction: str) -> None:
    """Layer 2 for test-engineer must be different from backend-developer."""
    be_prompt = assembler.assemble(
        dispatch_metadata={"role": "backend-developer", "terminal": "T1"},
        instruction=basic_instruction,
    )
    te_prompt = assembler.assemble(
        dispatch_metadata={"role": "test-engineer", "terminal": "T2"},
        instruction=basic_instruction,
    )

    # Role labels differ
    assert be_prompt.metadata["role"] != te_prompt.metadata["role"]
    # Context (L1+L2) differs between roles
    assert be_prompt.context != te_prompt.context
    # test-engineer context mentions test-specific content
    assert "test" in te_prompt.context.lower()


# ---------------------------------------------------------------------------
# test_layer1_always_included
# ---------------------------------------------------------------------------

def test_layer1_always_included(assembler: PromptAssembler, basic_instruction: str) -> None:
    """Base worker rules must appear in every assembled prompt regardless of role."""
    for role in ("backend-developer", "test-engineer", "frontend-developer", "architect"):
        prompt = assembler.assemble(
            dispatch_metadata={"role": role, "terminal": "T1"},
            instruction=basic_instruction,
        )
        # Layer 1 content includes billing safety and report discipline
        assert "billing" in prompt.context.lower() or "anthropic" in prompt.context.lower(), \
            f"Billing safety not found in L1 for role={role}"
        assert prompt.metadata["layer1_chars"] > 0, f"L1 empty for role={role}"


# ---------------------------------------------------------------------------
# test_layer1_scratch_cleanup_is_noninteractive (OI-104)
# ---------------------------------------------------------------------------

def test_layer1_scratch_cleanup_is_noninteractive(assembler: PromptAssembler, basic_instruction: str) -> None:
    """base_worker.md's cleanup instruction must never tell a worker to run a
    literal `rm -rf`/`rmdir` — Claude Code's own dangerous-rm safety check
    requires interactive approval for that regardless of
    --dangerously-skip-permissions, which hangs a headless dispatch forever
    (OI-104). The instruction must point workers at a non-rm alternative
    (python3 shutil.rmtree) instead.
    """
    # Scoped to Layer 1 alone (base_worker.md) — Layer 2 role files legitimately
    # keep "rm -rf*" in their own (separate, pre-existing) bash_deny_patterns
    # listing, which would otherwise pollute a whole-context substring check.
    layer1 = assembler._load_base()
    assert "temporary files" in layer1.lower()
    # The instruction must explicitly warn against rm -rf/rmdir (this sentence
    # itself legitimately contains the substring "rm -rf" as a warning, not a
    # suggested command)...
    assert "do not use `rm -rf`" in layer1.lower()
    # ...and no *standalone suggested* rm -rf/rm -r/rmdir invocation may appear
    # anywhere else in Layer 1 (only inside that one warning clause).
    warning_clause = "rm -rf`/`rmdir`"
    assert layer1.count(warning_clause) == 1
    scrubbed = layer1.replace(warning_clause, "")
    assert "rm -rf" not in scrubbed
    assert "rm -r " not in scrubbed
    assert "rmdir" not in scrubbed.lower()
    # The safe non-rm alternative must be present.
    assert "shutil.rmtree" in layer1

    # The alternative must be a GUARDED delete, not a blind recursive one —
    # swapping a gated `rm -rf` for an unguarded `shutil.rmtree` is a net
    # safety regression: a wrong literal path gets silently, recursively
    # deleted with no confirmation and no error (codex gate finding on PR
    # #1169). The guidance must resolve the target to a real path and refuse
    # deletion outside a recognized scope, instead of masking a bad path with
    # ignore_errors=True.
    assert "shutil.rmtree(target)" in layer1, (
        "the recommended rmtree call must take no ignore_errors=True argument "
        "— that flag would silently mask a wrong-path deletion instead of "
        "surfacing it"
    )
    assert "realpath" in layer1.lower(), (
        "guard must resolve the target to an absolute real path before deciding"
    )
    # NOTE: the actual refuse/allow predicates (home, tempdir, top-level dir,
    # outside-roots) are exercised by really RUNNING the snippet, not by
    # grepping for keywords here — see
    # TestScratchCleanupGuardExecutes below (OI-625).

    # Sanity: the assembled prompt still includes L1 verbatim (regression guard
    # against a future refactor silently dropping Layer 1 from the pipe input).
    prompt = assembler.assemble(
        dispatch_metadata={"role": "backend-developer", "terminal": "T1"},
        instruction=basic_instruction,
    )
    assert "shutil.rmtree" in prompt.context
    assert "realpath" in prompt.context.lower()


# ---------------------------------------------------------------------------
# TestScratchCleanupGuardExecutes (OI-625)
# ---------------------------------------------------------------------------
#
# test_layer1_scratch_cleanup_is_noninteractive above only checked that the
# guard's PROSE mentions the right keywords ("home", "tempdir", "refuse", ...).
# That is a weak guarantee: the wording could stay intact while the actual
# refuse/allow logic silently regresses (this is exactly the codex Round-2
# finding on PR #1169 — an earlier version of this guard swapped a gated
# `rm -rf` for an UNGUARDED `shutil.rmtree`, and a keyword-only test would
# not have caught that). These tests extract the embedded `python3 -c "..."`
# snippet out of base_worker.md's markdown fence and actually RUN it as a
# subprocess against real target/home/tmpdir combinations, asserting the
# observable refuse-vs-delete behavior rather than the wording.

_GUARD_SNIPPET_RE = re.compile(r'python3 -c "\n(.*?)\n\s*"\n\s*```', re.DOTALL)


def _extract_scratch_cleanup_guard(layer1: str) -> str:
    """Pull the guard's python source out of base_worker.md's ```bash fence
    and dedent it into runnable source (stripping the 2-space markdown-fence
    indent). Fails loudly if the fence shape ever changes, rather than
    silently no-op'ing the tests below."""
    match = _GUARD_SNIPPET_RE.search(layer1)
    assert match, "could not locate the `python3 -c \"...\"` guard snippet in base_worker.md"
    lines = [
        line[2:] if line.startswith("  ") else line
        for line in match.group(1).splitlines()
    ]
    return "\n".join(lines)


def _run_scratch_cleanup_guard(
    snippet_source: str, target: Path, home: Path, tmpdir: Path
) -> subprocess.CompletedProcess:
    """Run the guard snippet as a real subprocess with `target` substituted
    for the `<absolute-literal-path>` placeholder, and HOME/TMPDIR pointed at
    isolated test directories so the guard's home/tempdir scoping checks
    exercise controlled paths instead of the real developer machine."""
    source = snippet_source.replace("<absolute-literal-path>", str(target))
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["TMPDIR"] = str(tmpdir)
    return subprocess.run(
        [sys.executable, "-c", source],
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
    )


class TestScratchCleanupGuardExecutes:
    """OI-625: run the extracted guard against the cases named in the OI —
    /, a top-level dir, $HOME, a $HOME ancestor, and /var/tmp (outside the
    recognized roots) must all REFUSE; a subdir under $TMPDIR must ALLOW
    (i.e. actually delete). A future weakening of the guard predicates fails
    one of these, not just the prose."""

    @pytest.fixture()
    def guard_source(self, assembler: PromptAssembler) -> str:
        return _extract_scratch_cleanup_guard(assembler._load_base())

    @pytest.fixture()
    def scopes(self, tmp_path: Path) -> tuple[Path, Path]:
        home = tmp_path / "fakehome"
        home.mkdir()
        scratch_root = tmp_path / "scratchroot"
        scratch_root.mkdir()
        return home, scratch_root

    def test_refuses_filesystem_root(self, guard_source: str, scopes: tuple[Path, Path]) -> None:
        home, scratch_root = scopes
        result = _run_scratch_cleanup_guard(guard_source, Path("/"), home, scratch_root)
        assert result.returncode != 0
        assert "REFUSING" in result.stdout + result.stderr

    def test_refuses_top_level_directory(self, guard_source: str, scopes: tuple[Path, Path]) -> None:
        home, scratch_root = scopes
        # Deliberately nonexistent — the guard must refuse before ever
        # touching the filesystem, so a nonexistent target proves the refusal
        # happens purely from the path shape (dirname == "/"), not from a
        # missing-path short-circuit.
        target = Path("/nonexistent-top-level-dir-oi625-guardtest")
        result = _run_scratch_cleanup_guard(guard_source, target, home, scratch_root)
        assert result.returncode != 0
        assert "REFUSING" in result.stdout + result.stderr

    def test_refuses_home(self, guard_source: str, scopes: tuple[Path, Path]) -> None:
        home, scratch_root = scopes
        result = _run_scratch_cleanup_guard(guard_source, home, home, scratch_root)
        assert result.returncode != 0
        assert "REFUSING" in result.stdout + result.stderr
        assert home.is_dir(), "guard must never delete $HOME"

    def test_refuses_home_ancestor(self, guard_source: str, tmp_path: Path) -> None:
        home = tmp_path / "a" / "fakehome"
        home.mkdir(parents=True)
        scratch_root = tmp_path / "scratchroot"
        scratch_root.mkdir()
        ancestor = tmp_path / "a"
        result = _run_scratch_cleanup_guard(guard_source, ancestor, home, scratch_root)
        assert result.returncode != 0
        assert "REFUSING" in result.stdout + result.stderr
        assert home.is_dir(), "guard must never delete an ancestor of $HOME"

    def test_refuses_var_tmp_outside_recognized_roots(
        self, guard_source: str, scopes: tuple[Path, Path]
    ) -> None:
        home, scratch_root = scopes
        # /var/tmp looks like scratch space but is NOT one of the recognized
        # roots (tempfile.gettempdir()/$TMPDIR/'/tmp') — nonexistent leaf so a
        # regressed guard can do no real damage even if it fails to refuse.
        target = Path("/var/tmp") / f"vnx-oi625-guardtest-{os.getpid()}"
        result = _run_scratch_cleanup_guard(guard_source, target, home, scratch_root)
        assert result.returncode != 0
        assert "REFUSING" in result.stdout + result.stderr
        assert not target.exists()

    def test_allows_subdir_under_tempdir(self, guard_source: str, scopes: tuple[Path, Path]) -> None:
        home, scratch_root = scopes
        victim = scratch_root / "to-delete"
        victim.mkdir()
        (victim / "marker.txt").write_text("x")
        result = _run_scratch_cleanup_guard(guard_source, victim, home, scratch_root)
        assert result.returncode == 0
        assert "REFUSING" not in result.stdout + result.stderr
        assert not victim.exists(), "guard must actually delete a legitimate scratch subdir"

    def test_stripped_guard_would_have_failed_this_test(
        self, scopes: tuple[Path, Path]
    ) -> None:
        """Proof this test class has teeth: a guard with the safety checks
        stripped (the pre-#1169-class regression — unconditional
        `shutil.rmtree(target, ignore_errors=True)`) silently deletes $HOME
        instead of refusing. Guards against a future edit hollowing out the
        real snippet's predicates while this test file goes unchanged."""
        home, scratch_root = scopes
        stripped_snippet = (
            "import os, shutil, sys, tempfile\n"
            "target = os.path.realpath('<absolute-literal-path>')\n"
            "shutil.rmtree(target, ignore_errors=True)\n"
        )
        result = _run_scratch_cleanup_guard(stripped_snippet, home, home, scratch_root)
        assert "REFUSING" not in result.stdout + result.stderr
        assert not home.is_dir(), "sanity check: the stripped guard really does delete $HOME"


# ---------------------------------------------------------------------------
# test_unknown_role_falls_back_to_base
# ---------------------------------------------------------------------------

def test_unknown_role_falls_back_to_base(assembler: PromptAssembler, basic_instruction: str) -> None:
    """Unknown role must gracefully degrade — no exception, non-empty context."""
    prompt = assembler.assemble(
        dispatch_metadata={"role": "nonexistent-role-xyz", "terminal": "T1"},
        instruction=basic_instruction,
    )
    assert prompt is not None
    assert len(prompt.context) > 0
    # Falls back to base content — billing safety still present
    assert "billing" in prompt.context.lower() or "anthropic" in prompt.context.lower()
    assert prompt.metadata["role"] == "nonexistent-role-xyz"


# ---------------------------------------------------------------------------
# test_enrichments_appended_to_layer3
# ---------------------------------------------------------------------------

def test_enrichments_appended_to_layer3(assembler: PromptAssembler) -> None:
    """Repo map and intelligence blocks must appear in the instruction (L3)."""
    repo_map_text = "### Repo Map\n\nfoo.py: class Foo\n  def bar()"
    intelligence_text = "Pattern: always read before writing."
    historical_text = "Previous dispatch f57-pr1: success."

    prompt = assembler.assemble(
        dispatch_metadata={
            "role": "backend-developer",
            "terminal": "T1",
            "repo_map": repo_map_text,
            "intelligence": intelligence_text,
            "historical": historical_text,
        },
        instruction="Do the work.",
    )

    assert "foo.py" in prompt.instruction
    assert "always read before writing" in prompt.instruction
    assert "f57-pr1" in prompt.instruction
    assert prompt.metadata["enrichments_applied"] == ["repo_map", "intelligence", "historical"]


# ---------------------------------------------------------------------------
# test_to_pipe_input_format
# ---------------------------------------------------------------------------

def test_to_pipe_input_format(assembler: PromptAssembler, basic_instruction: str) -> None:
    """to_pipe_input() must produce: context + separator + DISPATCH INSTRUCTION header + instruction."""
    prompt = assembler.assemble(
        dispatch_metadata={"role": "backend-developer", "terminal": "T1"},
        instruction=basic_instruction,
    )
    pipe = prompt.to_pipe_input()

    assert "---" in pipe
    assert "DISPATCH INSTRUCTION:" in pipe
    assert basic_instruction in pipe
    # Context appears before the separator
    sep_idx = pipe.index("---")
    assert prompt.context[:50] in pipe[:sep_idx + 100]


# ---------------------------------------------------------------------------
# test_format_for_claude
# ---------------------------------------------------------------------------

def test_format_for_claude(assembler: PromptAssembler, basic_instruction: str) -> None:
    """format_for_provider('claude') must return a single pipe_input string."""
    prompt = assembler.assemble(
        dispatch_metadata={"role": "backend-developer", "terminal": "T1"},
        instruction=basic_instruction,
    )
    result = format_for_provider(prompt, "claude")

    assert "pipe_input" in result
    assert isinstance(result["pipe_input"], str)
    assert "system" not in result
    assert result["pipe_input"] == prompt.to_pipe_input()


# ---------------------------------------------------------------------------
# test_format_for_ollama
# ---------------------------------------------------------------------------

def test_format_for_ollama(assembler: PromptAssembler, basic_instruction: str) -> None:
    """format_for_provider('ollama') must split into system + prompt fields."""
    prompt = assembler.assemble(
        dispatch_metadata={"role": "backend-developer", "terminal": "T1"},
        instruction=basic_instruction,
    )
    result = format_for_provider(prompt, "ollama")

    assert "system" in result
    assert "prompt" in result
    assert result["system"] == prompt.context
    assert result["prompt"] == prompt.instruction
    assert "pipe_input" not in result


# ---------------------------------------------------------------------------
# test_format_for_gemini
# ---------------------------------------------------------------------------

def test_format_for_gemini(assembler: PromptAssembler, basic_instruction: str) -> None:
    """format_for_provider('gemini') must return system_instruction + prompt fields."""
    prompt = assembler.assemble(
        dispatch_metadata={"role": "backend-developer", "terminal": "T1"},
        instruction=basic_instruction,
    )
    result = format_for_provider(prompt, "gemini")

    assert "system_instruction" in result
    assert "prompt" in result
    assert result["system_instruction"] == prompt.context
    assert result["prompt"] == prompt.instruction


# ---------------------------------------------------------------------------
# test_format_for_codex
# ---------------------------------------------------------------------------

def test_format_for_codex(assembler: PromptAssembler, basic_instruction: str) -> None:
    """format_for_provider('codex') must return single pipe_input (no system field)."""
    prompt = assembler.assemble(
        dispatch_metadata={"role": "backend-developer", "terminal": "T1"},
        instruction=basic_instruction,
    )
    result = format_for_provider(prompt, "codex")

    assert "pipe_input" in result
    assert "system" not in result
    assert result["pipe_input"] == prompt.to_pipe_input()


# ---------------------------------------------------------------------------
# test_format_for_unknown_provider_raises
# ---------------------------------------------------------------------------

def test_format_for_unknown_provider_raises(assembler: PromptAssembler, basic_instruction: str) -> None:
    """format_for_provider must raise ValueError for unknown providers."""
    prompt = assembler.assemble(
        dispatch_metadata={"role": "backend-developer", "terminal": "T1"},
        instruction=basic_instruction,
    )
    with pytest.raises(ValueError, match="Unknown provider"):
        format_for_provider(prompt, "openai")


# ---------------------------------------------------------------------------
# test_permission_profile_in_layer2
# ---------------------------------------------------------------------------

def test_permission_profile_in_layer2(assembler: PromptAssembler, basic_instruction: str) -> None:
    """Layer 2 for backend-developer must include permission constraints."""
    prompt = assembler.assemble(
        dispatch_metadata={"role": "backend-developer", "terminal": "T1"},
        instruction=basic_instruction,
    )

    # Permission profile content from worker_permissions.yaml should be in L2
    assert "pytest" in prompt.context.lower() or "allowed" in prompt.context.lower(), \
        "Expected permission constraints (pytest, allowed tools) in L2 context"
    assert "rm -rf" in prompt.context or "denied" in prompt.context.lower(), \
        "Expected denied bash patterns in L2 context"


# ---------------------------------------------------------------------------
# test_target_header_stripped
# ---------------------------------------------------------------------------

def test_target_header_stripped(assembler: PromptAssembler) -> None:
    """[[TARGET:T1]] header must be stripped from the instruction."""
    raw = "[[TARGET:T1]]\nTrack: A\n\nDo the actual work here."
    prompt = assembler.assemble(
        dispatch_metadata={"role": "backend-developer", "terminal": "T1"},
        instruction=raw,
    )
    assert "[[TARGET:T1]]" not in prompt.instruction
    assert "Do the actual work here." in prompt.instruction


# ---------------------------------------------------------------------------
# test_dispatch_metadata_footer_in_layer3
# ---------------------------------------------------------------------------

def test_dispatch_metadata_footer_in_layer3(assembler: PromptAssembler, basic_instruction: str) -> None:
    """Dispatch-ID must appear in Layer 3 when dispatch_id is provided."""
    prompt = assembler.assemble(
        dispatch_metadata={
            "role": "backend-developer",
            "terminal": "T1",
            "dispatch_id": "abc-123",
            "gate": "f58-pr3",
        },
        instruction=basic_instruction,
    )
    assert "abc-123" in prompt.instruction
    assert "f58-pr3" in prompt.instruction


# ---------------------------------------------------------------------------
# test_no_enrichments_produces_minimal_layer3
# ---------------------------------------------------------------------------

def test_no_enrichments_produces_minimal_layer3(assembler: PromptAssembler) -> None:
    """With no enrichments, Layer 3 must equal the bare instruction."""
    instruction = "Simple task with no enrichments."
    prompt = assembler.assemble(
        dispatch_metadata={"role": "backend-developer", "terminal": "T1"},
        instruction=instruction,
    )
    assert prompt.instruction.strip() == instruction
    assert prompt.metadata["enrichments_applied"] == []


# ---------------------------------------------------------------------------
# Wave 4.5 PR-1 — provider-agnostic method tests
# ---------------------------------------------------------------------------

def test_to_pipe_input_unchanged_byte_identical(assembler: PromptAssembler) -> None:
    """Regression: to_pipe_input output is byte-for-byte unchanged after Wave 4.5 PR-1 refactor."""
    result = assembler.assemble(
        dispatch_metadata={"role": "backend-developer", "terminal": "T1"},
        instruction="test instruction",
    )
    pipe = result.to_pipe_input()
    assert "\n\n---\n\nDISPATCH INSTRUCTION:\n\n" in pipe
    assert pipe.endswith("test instruction")


def test_for_claude_subprocess_equals_to_pipe_input(assembler: PromptAssembler) -> None:
    """for_claude_subprocess() must be byte-identical to to_pipe_input()."""
    r = assembler.assemble(dispatch_metadata={"role": "backend-developer"}, instruction="x")
    assert r.for_claude_subprocess() == r.to_pipe_input()


def test_for_codex_subprocess_uses_dispatch_header(assembler: PromptAssembler) -> None:
    """for_codex_subprocess() delegates to format_for_provider('codex') — same as to_pipe_input()."""
    r = assembler.assemble(dispatch_metadata={"role": "backend-developer"}, instruction="x")
    pipe = r.for_codex_subprocess()
    assert "DISPATCH INSTRUCTION:" in pipe
    assert pipe.endswith("x")
    assert pipe == r.to_pipe_input()


def test_for_gemini_subprocess_uses_simple_separator(assembler: PromptAssembler) -> None:
    """for_gemini_subprocess() must use plain '---' separator with no 'DISPATCH INSTRUCTION' header."""
    r = assembler.assemble(dispatch_metadata={"role": "backend-developer"}, instruction="x")
    pipe = r.for_gemini_subprocess()
    assert "\n\n---\n\n" in pipe
    assert "DISPATCH INSTRUCTION" not in pipe
    assert pipe.endswith("x")


def test_for_litellm_provider_openai_shape(assembler: PromptAssembler) -> None:
    """for_litellm_provider() must return messages-array dict with system role entry + metadata (ADV-1 fix)."""
    r = assembler.assemble(dispatch_metadata={"role": "backend-developer"}, instruction="x")
    result = r.for_litellm_provider("deepseek")
    assert isinstance(result, dict)
    assert "system" not in result  # no top-level system key — system is in messages array
    assert result["messages"][0]["role"] == "system"
    assert result["messages"][0]["content"] == r.context
    assert result["messages"][1]["role"] == "user"
    assert result["messages"][1]["content"] == "x"
    assert result["metadata"]["provider"] == "deepseek"


# ---------------------------------------------------------------------------
# Wave 4.5 PR-2 — alignment + ADV-1 fix tests
# ---------------------------------------------------------------------------

def test_for_codex_subprocess_equals_format_for_provider_codex(assembler: PromptAssembler) -> None:
    """for_codex_subprocess() output must equal format_for_provider(assembled, 'codex')['pipe_input']."""
    r = assembler.assemble(dispatch_metadata={"role": "backend-developer"}, instruction="align-check")
    assert r.for_codex_subprocess() == format_for_provider(r, "codex")["pipe_input"]


def test_for_gemini_subprocess_equals_format_for_provider_gemini(assembler: PromptAssembler) -> None:
    """for_gemini_subprocess() must produce the same content as combining format_for_provider('gemini') fields."""
    r = assembler.assemble(dispatch_metadata={"role": "backend-developer"}, instruction="align-check")
    ffp = format_for_provider(r, "gemini")
    expected = f"{ffp['system_instruction']}\n\n---\n\n{ffp['prompt']}"
    assert r.for_gemini_subprocess() == expected


def test_for_litellm_provider_returns_messages_with_system_role(assembler: PromptAssembler) -> None:
    """ADV-1 fix: system context must be messages[0] with role='system', not a top-level 'system' key."""
    r = assembler.assemble(dispatch_metadata={"role": "backend-developer"}, instruction="litellm-test")
    result = r.for_litellm_provider("kimi")
    assert isinstance(result.get("messages"), list)
    assert len(result["messages"]) == 2
    assert result["messages"][0]["role"] == "system"
    assert result["messages"][0]["content"] == r.context
    assert result["messages"][1]["role"] == "user"
    assert result["messages"][1]["content"] == "litellm-test"
    assert "system" not in result
    assert result["metadata"]["provider"] == "kimi"


# ---------------------------------------------------------------------------
# A-bis-2: REPORT_PATH_PLACEHOLDER fill-in — the worker sees the absolute
# report path, not a bare "$VNX_DATA_DIR" it has to guess (the headless lane
# never exported that variable into the worker's own shell).
# ---------------------------------------------------------------------------

def test_report_path_filled_from_explicit_data_dir(
    assembler: PromptAssembler, basic_instruction: str, monkeypatch,
) -> None:
    """dispatch_metadata["data_dir"] resolves the absolute report path — the
    bare $VNX_DATA_DIR template must not survive into the assembled prompt."""
    monkeypatch.delenv("VNX_DATA_DIR", raising=False)
    monkeypatch.delenv("VNX_DATA_DIR_EXPLICIT", raising=False)

    prompt = assembler.assemble(
        dispatch_metadata={
            "role": "backend-developer",
            "dispatch_id": "20260907-abis2-report-path-central",
            "data_dir": "/Users/ops/.vnx-data/vnx-dev",
        },
        instruction=basic_instruction,
    )

    expected = "/Users/ops/.vnx-data/vnx-dev/unified_reports/20260907-abis2-report-path-central.md"
    assert expected in prompt.context
    assert "{{REPORT_PATH}}" not in prompt.context
    # Layer 1 (base_worker.md) must no longer show the bare template — Layer 2
    # role prompts (out of scope for this fix) may still legitimately carry
    # their own separate "$VNX_DATA_DIR" reference, so the check is scoped to
    # the Layer-1-only slice, not the whole combined context.
    layer1_only = prompt.context.split("\n\n---\n\n", 1)[0]
    assert "$VNX_DATA_DIR" not in layer1_only
    assert layer1_only.count(expected) == 2, (
        "base_worker.md references the report path in two places "
        "(Expected Output Structure + Report Location)"
    )


def test_report_path_falls_back_without_data_dir(
    assembler: PromptAssembler, basic_instruction: str, monkeypatch,
) -> None:
    """No data_dir anywhere (metadata or ambient env) -> the historical
    templated text is used, never the raw unresolved placeholder token."""
    monkeypatch.delenv("VNX_DATA_DIR", raising=False)
    monkeypatch.delenv("VNX_DATA_DIR_EXPLICIT", raising=False)

    prompt = assembler.assemble(
        dispatch_metadata={"role": "backend-developer", "terminal": "T1"},
        instruction=basic_instruction,
    )

    assert "$VNX_DATA_DIR/unified_reports/<dispatch_id>.md" in prompt.context
    assert "{{REPORT_PATH}}" not in prompt.context


def test_report_path_filled_from_ambient_two_key_contract(
    assembler: PromptAssembler, basic_instruction: str, monkeypatch,
) -> None:
    """No explicit data_dir in metadata: falls back to the ambient VNX_DATA_DIR
    + VNX_DATA_DIR_EXPLICIT=1 two-key contract already used fleet-wide
    (plan_gate_panel._resolve_data_dir et al.)."""
    monkeypatch.setenv("VNX_DATA_DIR", "/tmp/ambient-vnx-data")
    monkeypatch.setenv("VNX_DATA_DIR_EXPLICIT", "1")

    prompt = assembler.assemble(
        dispatch_metadata={
            "role": "backend-developer",
            "dispatch_id": "ambient-001",
        },
        instruction=basic_instruction,
    )

    assert "/tmp/ambient-vnx-data/unified_reports/ambient-001.md" in prompt.context


def test_report_path_ignores_ambient_data_dir_without_explicit_flag(
    assembler: PromptAssembler, basic_instruction: str, monkeypatch,
) -> None:
    """A bare inherited VNX_DATA_DIR without VNX_DATA_DIR_EXPLICIT=1 is
    pollution, not config — same rule as plan_gate_panel._resolve_data_dir."""
    monkeypatch.setenv("VNX_DATA_DIR", "/tmp/should-not-be-used")
    monkeypatch.delenv("VNX_DATA_DIR_EXPLICIT", raising=False)

    prompt = assembler.assemble(
        dispatch_metadata={
            "role": "backend-developer",
            "dispatch_id": "ambient-002",
        },
        instruction=basic_instruction,
    )

    assert "/tmp/should-not-be-used" not in prompt.context
    assert "$VNX_DATA_DIR/unified_reports/<dispatch_id>.md" in prompt.context


# ---------------------------------------------------------------------------
# worker footer (t0-context-diet PR 4): one footer, owned by code
# ---------------------------------------------------------------------------

import worker_footer


def _full_prompt(assembled: AssembledPrompt) -> str:
    return f"{assembled.context}\n\n{assembled.instruction}"


@pytest.mark.parametrize("role", ["backend-developer", "test-engineer", "quality-engineer"])
def test_worker_footer_appears_exactly_once(assembler: PromptAssembler, basic_instruction: str, role: str) -> None:
    assembled = assembler.assemble({"role": role, "terminal": "T1", "dispatch_id": "d-1"}, basic_instruction)
    text = _full_prompt(assembled)
    assert text.count(worker_footer.FOOTER_HEADING) == 1
    check = Path(worker_footer.__file__).resolve().parents[1] / "ci" / "pre_push_check.py"
    command = f"{worker_footer._check_interpreter()} {check} --record .vnx/report/d-1.pre-push.json"
    assert text.count(command) == 1
    assert text.count("Every commit body ends with the line `Dispatch-ID: d-1`") == 1
    assert "{{PRE_PUSH_COMMAND}}" not in text


@pytest.mark.parametrize("provider", ["claude", "codex", "litellm:kimi"])
def test_worker_footer_reaches_every_provider_format(assembler: PromptAssembler, basic_instruction: str, provider: str) -> None:
    assembled = assembler.assemble({"role": "backend-developer", "terminal": "T1"}, basic_instruction)
    formatted = format_for_provider(assembled, provider)
    assert str(formatted).count(worker_footer.FOOTER_HEADING) == 1


def test_reviewer_role_gets_no_footer(assembler: PromptAssembler, basic_instruction: str) -> None:
    assembled = assembler.assemble({"role": "reviewer", "terminal": "T3"}, basic_instruction)
    assert worker_footer.FOOTER_HEADING not in _full_prompt(assembled)


def test_with_footer_is_idempotent() -> None:
    once = worker_footer.with_footer("body", "backend-developer")
    assert worker_footer.with_footer(once, "backend-developer") == once


def test_missing_footer_file_raises_not_a_bare_prompt(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(worker_footer, "_FOOTER_PATH", tmp_path / "absent.md")
    with pytest.raises(worker_footer.WorkerFooterError):
        worker_footer.with_footer("body", "backend-developer")
    empty = tmp_path / "empty.md"
    empty.write_text("  \n")
    monkeypatch.setattr(worker_footer, "_FOOTER_PATH", empty)
    with pytest.raises(worker_footer.WorkerFooterError):
        worker_footer.with_footer("body", "backend-developer")


def test_legacy_role_route_carries_the_footer_once(monkeypatch, tmp_path: Path) -> None:
    import skill_context
    out = skill_context._legacy_claude_md_resolution("T9", "do it", "quality-engineer", "")
    assert out.count(worker_footer.FOOTER_HEADING) == 1


def test_footer_follows_the_fail_closed_role_gate() -> None:
    import skill_context
    build = skill_context._legacy_claude_md_resolution("T9", "do it", "quality-engineer", "")
    assert build.count(worker_footer.FOOTER_HEADING) == 1
    for role in ("nonexistent-role", "reviewer", "", None):
        out = skill_context._legacy_claude_md_resolution("T9", "do it", role, "")
        assert worker_footer.FOOTER_HEADING not in out, role
        assert worker_footer.with_footer("body", role) == "body", role


def _use_resolver(monkeypatch, resolver) -> None:
    sys.path.append(str(Path(worker_footer.__file__).resolve().parents[1]))
    import gate_runner
    monkeypatch.setattr(gate_runner, "resolve_review_interpreter", resolver)


def test_footer_names_the_projects_review_interpreter(monkeypatch) -> None:
    _use_resolver(monkeypatch, lambda: "/proj/.venv/bin/python")
    assert "`/proj/.venv/bin/python /" in worker_footer.render_footer("d-1")


@pytest.mark.parametrize("answer", [None, "", OSError("config unreadable")])
def test_footer_interpreter_falls_back_to_the_lanes_and_says_so(monkeypatch, caplog, answer) -> None:
    def resolver():
        if isinstance(answer, Exception):
            raise answer
        return answer

    _use_resolver(monkeypatch, resolver)
    with caplog.at_level("WARNING", logger="worker_footer"):
        assert f"`{sys.executable} /" in worker_footer.render_footer("d-1")
    assert "worker footer:" in caplog.text


@pytest.mark.parametrize("dispatch_id", [None, "", "../x", "/abs", "a..b", "d 1", "d;rm", "d-1\n"])
def test_footer_keeps_the_placeholder_for_a_missing_or_unsafe_id(dispatch_id) -> None:
    text = worker_footer.render_footer(dispatch_id)
    assert ".vnx/report/<dispatch_id>.pre-push.json" in text
    assert "`Dispatch-ID: <dispatch_id>`" in text


def test_legacy_role_route_renders_the_real_dispatch_id(monkeypatch) -> None:
    import skill_context
    monkeypatch.setattr("subprocess_dispatch._build_intelligence_section", lambda *a, **k: "")
    out = skill_context._inject_skill_context("T9", "do it", "quality-engineer", {"dispatch_id": "dlv-abc"})
    assert ".vnx/report/dlv-abc.pre-push.json" in out
    assert "`Dispatch-ID: dlv-abc`" in out
