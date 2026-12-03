"""The argv prefix of every codex review invocation (ADR-100 decision 4).

A reviewer reads and never writes, so codex starts with ``--sandbox read-only``. The flag is
on the command line because the operator's ``~/.codex/config.toml`` may set a wider
``sandbox_mode`` and the command line wins over it.
"""
from __future__ import annotations

CODEX_REVIEW_SANDBOX = "read-only"


def codex_review_argv_prefix() -> list[str]:
    """``codex exec --json --sandbox read-only``: the start of every codex review argv."""
    return ["codex", "exec", "--json", "--sandbox", CODEX_REVIEW_SANDBOX]
