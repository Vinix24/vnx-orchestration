"""Registry rows for `vnx msg` and the codex instruction allow-list (agent-messages MSG-K).

Dispatch-ID: dlv-af49fd4a5cbd
"""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))

import config_registry as cr  # noqa: E402

# key -> (type, default, requires_approval); every key has scope global.
ROWS = {
    "VNX_MSG_ENABLED": ("bool", "0", True),
    "VNX_MSG_DOORBELL": ("bool", "1", False),
    "VNX_MSG_CROSS_ACCOUNT": ("bool", "0", True),
    "VNX_MSG_DIR": ("string", "", True),
    "VNX_MSG_ROLES_FILE": ("string", "", True),
    "VNX_MSG_RING_AFTER_S": ("integer", "120", False),
    "VNX_MSG_RING_RETRIES": ("integer", "2", False),
    "VNX_MSG_STALE_H": ("integer", "24", False),
    "VNX_MSG_RETURN_S": ("integer", "7200", False),
    "VNX_MSG_SWEEP_FRESH_S": ("integer", "900", False),
    "VNX_MSG_RATE_PER_HOUR": ("integer", "20", False),
    "VNX_CODEX_INSTRUCTION_SOURCES": ("string", "", True),
}

# Read by agent_message_roles.py and agent_messages.py (ADR-115).
WIRED = {"VNX_MSG_ENABLED", "VNX_MSG_DIR", "VNX_MSG_ROLES_FILE"}


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("VNX_GLOBAL_CONFIG_FILE", str(tmp_path / "config.json"))
    for key in ROWS:
        monkeypatch.delenv(key, raising=False)
        monkeypatch.delenv(f"VNX_OVERRIDE_{key[4:]}", raising=False)


@pytest.mark.parametrize("key", sorted(ROWS))
def test_row_has_the_declared_shape(key):
    type_, default, approval = ROWS[key]
    entry = cr.CONFIG_REGISTRY[key]
    assert (entry.type, entry.default, entry.scope) == (type_, default, "global")
    assert entry.requires_approval is approval
    assert entry.read_site_wired is (key in WIRED)


def test_switches_are_off_the_doorbell_is_on_and_the_allow_list_is_empty():
    assert cr.get_bool("VNX_MSG_ENABLED") is False
    assert cr.get_bool("VNX_MSG_CROSS_ACCOUNT") is False
    assert cr.get_bool("VNX_MSG_DOORBELL") is True
    assert cr.resolve_with_source("VNX_CODEX_INSTRUCTION_SOURCES") == ("", "default")


@pytest.mark.parametrize("key", sorted(ROWS))
def test_a_global_value_is_returned_with_its_source(key, tmp_path):
    (tmp_path / "config.json").write_text(
        json.dumps({"version": 1, "values": {key: {"value": "7"}}}), encoding="utf-8")
    assert cr.resolve_with_source(key) == ("7", "global_config")
