#!/usr/bin/env python3
"""
Regression tests for Codex round-2 blocking finding 3 on PR #316 (findings 1
and 2 were in the removed dispatcher loop).

Finding 3: scripts/lib/dispatch_create.sh::extract_context_files piped
           awk through `grep '^\\[\\[@'` inside a `set -euo pipefail`
           command substitution. When a dispatch had no inline `[[@...]]`
           context refs grep exited 1, pipefail propagated nonzero, and
           the YAML-frontmatter fallback never ran.
"""

from __future__ import annotations

import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
DISPATCH_CREATE_SH = REPO_ROOT / "scripts" / "lib" / "dispatch_create.sh"


def _function_body(text: str, signature: str) -> str:
    """Return the brace-balanced body of a bash function declaration."""
    idx = text.find(signature)
    assert idx != -1, f"function {signature!r} not found"
    start = text.find("{", idx)
    depth = 0
    for i, ch in enumerate(text[start:], start):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    raise AssertionError(f"unbalanced braces for {signature!r}")


# ---------------------------------------------------------------------------
# Finding 3 — extract_context_files aborted on missing inline refs
# ---------------------------------------------------------------------------


class TestExtractContextFilesPipefailSafe:
    def test_pipeline_terminator_present(self):
        """The grep pipeline must be guarded with `|| true` so a no-match
        exit-1 cannot propagate through pipefail and abort the function."""
        text = DISPATCH_CREATE_SH.read_text()
        body = _function_body(text, "extract_context_files()")
        assert "grep '^\\[\\[@' || true" in body, (
            "extract_context_files must terminate the grep pipeline with "
            "`|| true` so pipefail does not propagate a no-match exit "
            "out of the command substitution"
        )

    def test_dispatch_create_parses(self):
        """`bash -n` succeeds on the dispatch_create library."""
        result = subprocess.run(
            ["bash", "-n", str(DISPATCH_CREATE_SH)],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr

    def _missing_dependencies(self) -> list[str]:
        missing: list[str] = []
        for tool in ("bash", "awk", "grep", "tr"):
            if shutil.which(tool) is None:
                missing.append(tool)
        return missing

    def test_extract_context_files_yaml_fallback(self, tmp_path: Path):
        """When the dispatch has no inline [[@...]] context refs, the
        function must NOT abort — it must run the YAML frontmatter fallback
        and emit context_files entries."""
        missing = self._missing_dependencies()
        if missing:
            pytest.skip(f"required tool(s) missing: {missing}")

        dispatch = tmp_path / "no-inline-refs.md"
        dispatch.write_text(
            textwrap.dedent(
                """
                ---
                track: A
                role: backend-developer
                context_files:
                  - docs/spec.md
                  - scripts/foo.py
                other_field: ignored
                ---

                Instruction: do the thing
                [[DONE]]
                """
            ).strip()
            + "\n"
        )

        # Source the library and call extract_context_files under the same
        # `set -euo pipefail` as a strict caller. The function must
        # complete (rc=0) and emit the YAML-list fallback entries.
        probe = tmp_path / "probe.sh"
        probe.write_text(
            textwrap.dedent(
                f"""
                #!/bin/bash
                set -euo pipefail
                # Stub log() — dispatch_create.sh references it via map_role_to_skill,
                # but extract_context_files itself does not call it.
                log() {{ :; }}
                source "{DISPATCH_CREATE_SH}"
                extract_context_files "{dispatch}"
                echo "RC:$?"
                """
            ).strip()
            + "\n"
        )

        result = subprocess.run(
            ["bash", str(probe)],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, (
            f"extract_context_files aborted under pipefail\n"
            f"rc={result.returncode}\nstdout={result.stdout!r}\n"
            f"stderr={result.stderr!r}"
        )
        # YAML fallback should have emitted both list entries.
        assert "docs/spec.md" in result.stdout
        assert "scripts/foo.py" in result.stdout
        # And the function should have returned 0 (final RC line).
        assert "RC:0" in result.stdout

    def test_extract_context_files_inline_refs_still_work(self, tmp_path: Path):
        """Sanity: inline [[@...]] refs still take precedence over YAML."""
        missing = self._missing_dependencies()
        if missing:
            pytest.skip(f"required tool(s) missing: {missing}")

        dispatch = tmp_path / "inline-refs.md"
        dispatch.write_text(
            textwrap.dedent(
                """
                ---
                track: A
                role: backend-developer
                context_files:
                  - docs/should-not-appear.md
                ---

                Context: see refs below
                [[@scripts/alpha.sh]]
                [[@scripts/beta.sh]]

                Instruction: do the thing
                [[DONE]]
                """
            ).strip()
            + "\n"
        )

        probe = tmp_path / "probe_inline.sh"
        probe.write_text(
            textwrap.dedent(
                f"""
                #!/bin/bash
                set -euo pipefail
                log() {{ :; }}
                source "{DISPATCH_CREATE_SH}"
                extract_context_files "{dispatch}"
                """
            ).strip()
            + "\n"
        )

        result = subprocess.run(
            ["bash", str(probe)],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        assert "[[@scripts/alpha.sh]]" in result.stdout
        assert "[[@scripts/beta.sh]]" in result.stdout
        # YAML fallback must NOT run when inline refs are present.
        assert "should-not-appear" not in result.stdout
