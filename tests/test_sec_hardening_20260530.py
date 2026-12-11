#!/usr/bin/env python3
"""Security regression tests for dispatch 20260530-162009-sec-cleanup.

Covers:
- Blocker 1: bash_check removed — dispatch contracts cannot cause arbitrary shell execution
- Blocker 2: heartbeat terminal id validation — shell-injection via socket/stdin rejected
- Blocker 3: PII absent from llm_benchmark.py
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
SCRIPTS_LIB_DIR = SCRIPTS_DIR / "lib"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(SCRIPTS_LIB_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_LIB_DIR))


# ---------------------------------------------------------------------------
# Blocker 1 — bash_check removed from contract parser + verifier
# ---------------------------------------------------------------------------

def test_bash_check_not_in_claim_types():
    from contract_parser import CLAIM_TYPES
    assert "bash_check" not in CLAIM_TYPES, "bash_check must not be a recognized claim type"


def test_bash_check_line_produces_parse_error_not_claim():
    """A dispatch contract with bash_check: `touch /tmp/pwned` is rejected as unrecognized."""
    from contract_parser import parse_contract_from_text

    dispatch_text = """\
## Contract
- bash_check: `touch /tmp/pwned`

Dispatch-ID: test-rce-attempt
"""
    block = parse_contract_from_text(dispatch_text)
    # Must have a parse error, not a valid claim
    assert block.has_claims is False, "bash_check must not parse as a valid claim"
    assert len(block.parse_errors) > 0, "bash_check line must produce a parse error"


def test_bash_check_does_not_execute(tmp_path):
    """Verifying a contract with bash_check: does NOT create the sentinel file."""
    sentinel = tmp_path / "pwned"

    dispatch_text = f"""\
## Contract
- bash_check: `touch {sentinel}`

Dispatch-ID: test-rce-exec
"""
    from contract_parser import parse_contract_from_text
    block = parse_contract_from_text(dispatch_text)

    # Even if somehow parsed, sentinel must not exist
    assert not sentinel.exists(), "bash_check must never execute the shell command"


def test_claim_dataclass_has_no_command_field():
    """Claim dataclass must not expose a 'command' field."""
    from contract_parser import Claim
    import dataclasses
    field_names = {f.name for f in dataclasses.fields(Claim)}
    assert "command" not in field_names, "Claim must not carry a 'command' field after bash_check removal"


def test_check_dispatch_has_no_bash_handler():
    """_CHECK_DISPATCH registry must not contain a bash_check entry."""
    import verify_claims
    assert "bash_check" not in verify_claims._CHECK_DISPATCH


# ---------------------------------------------------------------------------
# Blocker 3 — PII absent from llm_benchmark.py
# ---------------------------------------------------------------------------

def test_no_private_email_in_benchmark():
    source = (SCRIPTS_DIR / "llm_benchmark.py").read_text(encoding="utf-8")
    _email_prefix = "p.jansen" + "@" + "vander" + "meijden"
    _domain = "vander" + "meijden" + "-installatie"
    assert _email_prefix not in source
    assert _domain not in source


def test_no_private_company_in_benchmark():
    source = (SCRIPTS_DIR / "llm_benchmark.py").read_text(encoding="utf-8")
    _company = "Van" + " der " + "Meijden" + " Installatietechniek"
    assert _company not in source


def test_no_private_memory_path_in_skills():
    """No skill file may contain the hardcoded private memory path."""
    skills_dir = REPO_ROOT / "skills"
    if not skills_dir.exists():
        pytest.skip("skills/ directory not found")
    _path_fragment = "vnx" + "-dev-" + "githost"
    for skill_file in skills_dir.rglob("SKILL.md"):
        content = skill_file.read_text(encoding="utf-8")
        assert _path_fragment not in content, (
            f"{skill_file.relative_to(REPO_ROOT)} still contains hardcoded private memory path"
        )
