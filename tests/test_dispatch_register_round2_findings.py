"""Regression tests for round-2 codex finding 3 against PR #302.

``queue_auto_accept.sh`` recorded ``dispatch_created`` AFTER the mv with stderr
suppressed: a transient register failure left the dispatch invisible to
register-backed reporting forever. The emit now precedes the mv. Findings 1 and 2
were in the delivery functions of the removed markdown dispatcher.
"""

from __future__ import annotations

import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
QUEUE_SH = PROJECT_ROOT / "scripts" / "queue_auto_accept.sh"


# ---------------------------------------------------------------------------
# Finding 3: queue_auto_accept emits dispatch_created BEFORE the mv
# ---------------------------------------------------------------------------

class TestQueueAutoAcceptOrdering:
    """The dispatch_created emit must precede the mv so the register can never
    miss a dispatch that successfully landed in pending/."""

    def test_dispatch_created_emit_precedes_mv(self):
        """Source-level check: the python register call appears BEFORE the mv
        within the for-loop body that promotes queue/ → pending/."""
        source = QUEUE_SH.read_text(encoding="utf-8")

        # Locate the inner for loop body
        for_match = re.search(r"for f in \"\$QUEUE_DIR\"/\*\.md", source)
        assert for_match, "Queue iteration loop not found"
        body = source[for_match.start() :]
        # Find the dispatch_created emit (python invocation) and the mv call
        emit_match = re.search(
            r"python3.*dispatch_register\.py.*append\s+dispatch_created", body
        )
        # The mv that promotes the file (after the dedup early-return) — the FIRST
        # mv in the body is the queue→pending mv
        mv_match = re.search(
            r"^\s*(?:if\s+!\s+)?mv\s+\"\$f\"\s+\"\$target\"", body, re.MULTILINE
        )
        assert emit_match, "dispatch_created emit not found in queue_auto_accept loop"
        assert mv_match, "queue→pending mv not found in queue_auto_accept loop"
        assert emit_match.start() < mv_match.start(), (
            "dispatch_created emit must appear BEFORE the queue→pending mv. "
            "Otherwise a transient register-write failure leaves the dispatch "
            "in pending/ but invisible to register-backed reporting forever."
        )

    def test_emit_captures_stderr_for_diagnostics(self):
        """The emit must capture stderr (not silently >/dev/null) so diagnostic
        output is preserved when the python invocation fails."""
        source = QUEUE_SH.read_text(encoding="utf-8")
        # Find the dispatch_created emit block
        block_match = re.search(
            r"python3 \"\$VNX_HOME/scripts/lib/dispatch_register\.py\" append dispatch_created[^\n]*\n[^\n]*\n",
            source,
        )
        assert block_match, "dispatch_created emit block not found"
        block = block_match.group(0)
        assert "2>&1" in block or "_reg_stderr" in block, (
            "dispatch_created emit must capture stderr (e.g. via 2>&1) so that "
            "register-write diagnostics are preserved on failure. Block:\n" + block
        )

    def test_emit_failure_logs_warning_with_diagnostic_info(self):
        """Failure-handling block must echo the captured stderr / rc for diagnosis."""
        source = QUEUE_SH.read_text(encoding="utf-8")
        # The warning echo on _reg_rc != 0
        warning_match = re.search(
            r'echo "\[auto-accept\] WARNING: dispatch_created emit failed[^"]+"',
            source,
        )
        assert warning_match, "Warning echo for failed dispatch_created emit not found"
        warning = warning_match.group(0)
        assert "$_reg_rc" in warning or "rc=" in warning, (
            "Warning must include the rc / stderr from the failed emit so the "
            "operator has actionable diagnostic info: " + warning
        )


# ---------------------------------------------------------------------------
# End-to-end: run queue_auto_accept's loop body once and verify ordering
# ---------------------------------------------------------------------------

class TestQueueAutoAcceptRuntimeOrdering:
    """Execute the queue_auto_accept loop body with stubs and verify that
    register emit happens before the mv at runtime (not just textually)."""

    def test_runtime_emit_before_mv(self, tmp_path):
        actions_log = tmp_path / "actions.log"
        queue_dir = tmp_path / "queue"
        pending_dir = tmp_path / "pending"
        queue_dir.mkdir()
        pending_dir.mkdir()
        dispatch_id = "runtime-order-001"
        (queue_dir / f"{dispatch_id}.md").write_text("# stub\n", encoding="utf-8")

        fake_vnx_home = tmp_path / "vnx_home"
        (fake_vnx_home / "scripts" / "lib").mkdir(parents=True)
        register_stub = fake_vnx_home / "scripts" / "lib" / "dispatch_register.py"
        register_stub.write_text(
            textwrap.dedent(
                f"""\
                #!/usr/bin/env python3
                import sys, time
                with open("{actions_log}", "a", encoding="utf-8") as fh:
                    fh.write(f"REGISTER\\t{{time.time_ns()}}\\t{{' '.join(sys.argv[1:])}}\\n")
                sys.exit(0)
                """
            ),
            encoding="utf-8",
        )
        register_stub.chmod(0o755)

        # Extract just the loop body (the for ... done block) and run it once
        source = QUEUE_SH.read_text(encoding="utf-8")
        loop_match = re.search(
            r"(for f in \"\$QUEUE_DIR\"/\*\.md; do.*?^\s*done)",
            source,
            re.DOTALL | re.MULTILINE,
        )
        assert loop_match, "Could not extract for-loop body"
        loop_body = loop_match.group(1)

        script = textwrap.dedent(
            f"""\
            #!/bin/bash
            set -uo pipefail

            QUEUE_DIR="{queue_dir}"
            PENDING_DIR="{pending_dir}"
            VNX_HOME="{fake_vnx_home}"
            moved=0

            real_mv() {{ command mv "$@"; }}
            mv() {{
                local ts
                ts=$(python3 -c 'import time; print(time.time_ns())')
                echo "MV"$'\\t'"$ts"$'\\t'"$*" >> "{actions_log}"
                real_mv "$@"
            }}

{loop_body}
            """
        )

        subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)

        actions = actions_log.read_text(encoding="utf-8").splitlines()
        register_ts = None
        mv_ts = None
        for line in actions:
            parts = line.split("\t")
            if len(parts) < 3:
                continue
            kind, ts, payload = parts[0], parts[1], parts[2]
            if kind == "REGISTER" and "dispatch_created" in payload and register_ts is None:
                register_ts = int(ts)
            if kind == "MV" and mv_ts is None:
                mv_ts = int(ts)
        assert register_ts is not None, f"dispatch_created register call not made. Actions: {actions}"
        assert mv_ts is not None, f"mv not made. Actions: {actions}"
        assert register_ts < mv_ts, (
            f"At runtime, dispatch_created ({register_ts}) must be emitted "
            f"BEFORE the mv ({mv_ts}). Actions: {actions}"
        )
        # And the mv actually moved the file
        assert (pending_dir / f"{dispatch_id}.md").exists()
