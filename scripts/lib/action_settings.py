"""ADR-118 decision 13: the one reading rule for the settings of the approval box."""
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import config_registry
import standing_grants

_WHOLE = re.compile(r"[0-9]{1,9}")  # longer than nine digits is no real time in hours or seconds
_MAX_H = 87_600  # ten years; more hours can overflow a ``datetime``


@dataclass(frozen=True)
class Settings:
    mode: str  # off, shadow, trial or on
    expiry_h: int
    approval_ttl_h: int
    unclaimed_h: int
    claim_lease_s: int
    probe_max_age_h: int
    revision_rounds: int
    revision_due_h: int
    content_dir: Optional[str]  # None when empty


def read(project_id: str, state_dir: Path) -> Settings:
    """The approved project row or the default, per key; every doubt is the default. Never raises."""
    def value(key: str):  # the reader of ADR-116 decision 9: no environment, no global file
        return standing_grants._setting(key, project_id, state_dir)

    def number(key: str) -> int:
        text = value(key)
        most = _MAX_H if key.endswith("_H") else 10**9
        if isinstance(text, str) and _WHOLE.fullmatch(text) and 1 <= int(text) <= most:
            return int(text)
        return int(config_registry.CONFIG_REGISTRY[key].default)

    mode, folder = value("VNX_BUSINESS"), value("VNX_ACTION_CONTENT_DIR")
    switch = config_registry.CONFIG_REGISTRY["VNX_BUSINESS"]
    return Settings(
        mode=mode if mode in switch.allowed_values else switch.default,
        expiry_h=number("VNX_ACTION_EXPIRY_H"),
        approval_ttl_h=number("VNX_ACTION_APPROVAL_TTL_H"),
        unclaimed_h=number("VNX_ACTION_UNCLAIMED_H"),
        claim_lease_s=number("VNX_ACTION_CLAIM_LEASE_S"),
        probe_max_age_h=number("VNX_ACTION_PROBE_MAX_AGE_H"),
        revision_rounds=number("VNX_ACTION_REVISION_ROUNDS"),
        revision_due_h=number("VNX_ACTION_REVISION_DUE_H"),
        content_dir=folder if isinstance(folder, str) and folder else None,
    )
