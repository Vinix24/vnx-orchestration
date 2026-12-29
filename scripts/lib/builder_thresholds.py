"""The thresholds of a guarded builder, in seconds (ADR-112, decisions 3 and 9), read by ``builder_guard``."""

import logging
import math
import os
from dataclasses import dataclass
from typing import Any

from config_registry import CONFIG_REGISTRY

logger = logging.getLogger(__name__)
STALL_NAME, STALL_RANGE = "VNX_BUILDER_STALL_SECONDS", (600, 14400)
WAIT_NAME, WAIT_RANGE = "VNX_BUILDER_WAIT_WARN_SECONDS", (600, 86400)
DEADLINE_RANGE = (300, 14400)  # of the deadline_seconds that VNX_TOTAL_DEADLINE stands in for


@dataclass(frozen=True)
class Thresholds:
    stall_window: float  # silence before a builder can be judged as hanging
    wait_limit: float  # silence before a warning, and between two of them
    deadline: float  # age at which the deadline warning goes out; never a stop


def _seconds(name: str, raw: Any, bounds: tuple, fallback: float) -> float:
    """*raw* in seconds, or *fallback*: without a word when it is not set, with one warning when it is unusable."""
    if raw is None or not str(raw).strip():
        return fallback
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = math.nan  # inside no range
    if bounds[0] <= value <= bounds[1]:
        return value
    logger.warning("builder_thresholds: %s is no number from %d to %d, its fallback applies", name, *bounds)
    return fallback


def thresholds(deadline_seconds: float) -> Thresholds:
    """The thresholds of one run; an unusable setting falls back and never raises."""
    stall = wait = None
    try:
        import config_runtime  # noqa: PLC0415
        stall, wait = config_runtime.get(STALL_NAME), config_runtime.get(WAIT_NAME)
    except Exception as exc:  # noqa: BLE001 - config trouble must not stop a builder
        logger.warning("builder_thresholds: reading %s and %s failed: %s", STALL_NAME, WAIT_NAME, type(exc).__name__)
    window = _seconds(STALL_NAME, stall, STALL_RANGE, float(CONFIG_REGISTRY[STALL_NAME].default))
    return Thresholds(
        stall_window=_seconds("VNX_CHUNK_TIMEOUT", os.environ.get("VNX_CHUNK_TIMEOUT"), STALL_RANGE, window),
        wait_limit=_seconds(WAIT_NAME, wait, WAIT_RANGE, float(CONFIG_REGISTRY[WAIT_NAME].default)),
        deadline=_seconds("VNX_TOTAL_DEADLINE", os.environ.get("VNX_TOTAL_DEADLINE"), DEADLINE_RANGE, float(deadline_seconds)),
    )
