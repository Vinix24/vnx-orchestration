"""Shared constants, data classes, logging helpers, and model normalization."""

import json
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

# scripts/ directory (one level above this package)
_SCRIPTS_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_SCRIPTS_DIR / "lib"))
try:
    from vnx_paths import ensure_env
except Exception as exc:
    raise SystemExit(f"Failed to load vnx_paths: {exc}")

PATHS = ensure_env()
SCRIPT_DIR = _SCRIPTS_DIR
VNX_BASE = Path(PATHS["VNX_HOME"])
STATE_DIR = Path(PATHS["VNX_STATE_DIR"])
DB_PATH = STATE_DIR / "quality_intelligence.db"

CLAUDE_PROJECTS_DIR = Path(
    os.environ.get("CLAUDE_PROJECTS_DIR", str(Path.home() / ".claude" / "projects"))
)
ANALYZER_VERSION = "1.1.0"

def llm_strategy() -> str:
    import config_runtime
    return config_runtime.get("VNX_ANALYZER_LLM")


def ollama_model() -> str:
    import config_runtime
    return config_runtime.get("VNX_OLLAMA_MODEL")

# The claude-max lane passes no --model: the CLI runs its own configured default, which the
# fabric cannot read. The cost-ledger line names the model the CLI reports in its JSON and
# falls back to this label only when the child named none (a timeout, a crash).
CLAUDE_MAX_MODEL = "sonnet"
DEEPSEEK_HARNESS_MODEL = "deepseek-flash"
# A run below this DeepSeek balance (USD) is skipped loudly before any session is sent.
DEEPSEEK_MIN_BALANCE_USD = 0.50
# /user/balance may list only a CNY row while is_available is true. The minimum then
# applies per currency: 3.50 CNY is 0.50 USD at roughly 7.1 CNY/USD, rounded down so the
# CNY gate is never stricter than the USD one.
DEEPSEEK_MIN_BALANCE_CNY = 3.50

# When the strategy is "auto", refuse the claude path when the unanalyzed session
# backlog exceeds this threshold (the cost brake). Protects against metered-spend landmines
# on large backfills. An operator can override with VNX_ANALYZER_LLM=claude-only.
AUTO_CLAUSE_MAX_SESSIONS = 50

# Content-boundary lane (operator 03-10): deep analysis of client, personal and unknown sessions
# runs on Claude only, at most this many calls per run. Over the cap the session is deferred to
# the next night, never sent to another provider. Read at call time so a run can be re-capped.
RESTRICTED_CLAUDE_CAP_DEFAULT = 20


def restricted_claude_cap() -> int:
    import config_runtime
    raw = config_runtime.get("VNX_ANALYZER_RESTRICTED_CLAUDE_CAP")
    try:
        return max(0, int(raw)) if raw.strip() else RESTRICTED_CLAUDE_CAP_DEFAULT
    except ValueError:
        return RESTRICTED_CLAUDE_CAP_DEFAULT


DEEP_THRESHOLD_TOKENS = 100_000
DEEP_THRESHOLD_TOOLS = 100

TERMINAL_PATTERNS = {
    "T-MANAGER": re.compile(r"T-MANAGER", re.IGNORECASE),
    "T0": re.compile(r"(?:^|-)T0(?:$|-)", re.IGNORECASE),
    "T1": re.compile(r"(?:^|-)T1(?:$|-)", re.IGNORECASE),
    "T2": re.compile(r"(?:^|-)T2(?:$|-)", re.IGNORECASE),
    "T3": re.compile(r"(?:^|-)T3(?:$|-)", re.IGNORECASE),
}

TOOL_NAMES = {"Read", "Edit", "Bash", "Grep", "Write", "Task", "Glob",
              "WebFetch", "WebSearch", "NotebookEdit", "MultiEdit"}

MODEL_PATTERNS = [
    (re.compile(r"claude-opus", re.IGNORECASE), "claude-opus"),
    (re.compile(r"claude-sonnet", re.IGNORECASE), "claude-sonnet"),
    (re.compile(r"claude-haiku", re.IGNORECASE), "claude-haiku"),
    (re.compile(r"codex", re.IGNORECASE), "codex"),
    (re.compile(r"gemini", re.IGNORECASE), "gemini"),
    (re.compile(r"gpt-?4", re.IGNORECASE), "gpt-4"),
    (re.compile(r"o[134]-", re.IGNORECASE), "openai-reasoning"),
]


def normalize_model(raw_model: str) -> str:
    if not raw_model:
        return "unknown"
    for pattern, family in MODEL_PATTERNS:
        if pattern.search(raw_model):
            return family
    return "unknown"


class Colors:
    GREEN = '\033[92m'
    RED = '\033[91m'
    YELLOW = '\033[93m'
    BLUE = '\033[94m'
    CYAN = '\033[96m'
    RESET = '\033[0m'


def log(level: str, message: str):
    timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    color_map = {
        'INFO': Colors.BLUE, 'SUCCESS': Colors.GREEN,
        'WARNING': Colors.YELLOW, 'ERROR': Colors.RED,
        'ANALYZE': Colors.CYAN,
    }
    color = color_map.get(level, Colors.RESET)
    print(f"[{timestamp}] {color}[{level}]{Colors.RESET} {message}")


@dataclass
class SessionMetrics:
    session_id: str = ""
    project_path: str = ""
    terminal: str = "unknown"
    session_date: str = ""
    dispatch_id: str = ""
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    cache_creation_tokens: int = 0
    cache_read_tokens: int = 0
    tool_calls_total: int = 0
    tool_read_count: int = 0
    tool_edit_count: int = 0
    tool_bash_count: int = 0
    tool_grep_count: int = 0
    tool_write_count: int = 0
    tool_task_count: int = 0
    tool_other_count: int = 0
    message_count: int = 0
    user_message_count: int = 0
    assistant_message_count: int = 0
    duration_minutes: float = 0.0
    file_size_bytes: int = 0
    session_model: str = ""
    cwd: str = ""


@dataclass
class SessionFlags:
    has_error_recovery: bool = False
    has_context_reset: bool = False
    context_reset_count: int = 0
    has_large_refactor: bool = False
    has_test_cycle: bool = False
    primary_activity: str = "unknown"


@dataclass
class RunStats:
    sessions_analyzed: int = 0
    sessions_deep: int = 0
    deep_attempts: int = 0
    deep_failures: int = 0
    deep_failure_reasons: Dict[str, int] = field(default_factory=dict)
    deep_failure_causes: Dict[str, int] = field(default_factory=dict)
    deep_config_skips: int = 0
    deep_disabled_skips: int = 0
    deep_open_sessions: int = 0
    total_tokens: int = 0
    errors: int = 0
    skipped: int = 0
    sessions_by_origin: Dict[str, int] = field(default_factory=dict)
    deep_restricted_claude: int = 0
    deep_restricted_deferred: int = 0
    deep_no_lane_deferred: int = 0
    account_counts: Dict[str, int] = field(default_factory=dict)
    deep_client_refused: int = 0
    waiting_too_long: Dict[str, int] = field(default_factory=dict)
    refusal_state: str = ""
    refusal_waiting: int = 0
    suggestions: List[dict] = field(default_factory=list)


def deep_all_skipped_by_switch(stats: "RunStats | None") -> bool:
    """True when every non-restricted deep session of the run was skipped by the provider switch.

    Nothing was analysed and nothing failed or was skipped for another reason: the beacon says
    ``degraded`` with reason ``provider_switched_off``, not ``ok``. The restricted path (claude
    only) is not part of this count.
    """
    if stats is None or stats.deep_disabled_skips <= 0:
        return False
    return (stats.deep_attempts == 0 and stats.deep_config_skips == 0
            and stats.deep_disabled_skips == stats.deep_open_sessions)


def deep_none_attempted(stats: "RunStats | None") -> bool:
    """True when sessions were due for deep analysis, none was attempted and none ran for nothing.

    Deferred restricted sessions, config gaps and switched-off lanes all leave
    ``deep_attempts`` at 0 without a failure; the run analysed nothing it was asked to
    (OI-2043). A session of a client that said no was not due. Not a failure (``fail`` stays for all-failed runs) but not ``ok`` either.
    """
    if stats is None or stats.deep_attempts > 0:
        return False
    return (stats.deep_restricted_deferred - stats.deep_client_refused + stats.deep_config_skips
            + stats.deep_disabled_skips + stats.deep_no_lane_deferred) > 0


def format_failure_reasons(reasons: Dict[str, int]) -> str:
    """Render ``{"timeout": 2, "empty": 1}`` as ``timeout x2, empty x1`` (most frequent first)."""
    if not reasons:
        return "reden onbekend"
    ordered = sorted(reasons.items(), key=lambda kv: (-kv[1], kv[0]))
    return ", ".join(f"{reason} x{count}" for reason, count in ordered)


def fail_closed_exit_code(stats: "RunStats | None") -> int:
    """Return a non-zero exit code when the run failed closed (OI-862, OI-1258).

    A run whose every session errored is a failed run and must not exit 0:
    the per-session exception handler in the runner already counted the
    errors, and a nightly pipeline that prints "Errors: N" with no analyzed
    session would otherwise report launchd status 0 — the same silent-failure
    pattern this chain exists to catch. Partial runs (some sessions analyzed)
    stay green so a single session hiccup does not alarm the nightly job.

    OI-1258 adds the deep-analysis half of the same failure: a run that
    attempted deep analysis on N sessions and produced no usable result on
    any of them also exits non-zero. Without it, a night where every deep
    call failed read as "deep_analyzed=0" — indistinguishable from "nothing
    was tried" — and launchd stayed green.
    """
    if stats is None:
        return 0
    if stats.errors > 0 and stats.sessions_analyzed == 0:
        return 1
    if stats.deep_attempts > 0 and stats.deep_failures >= stats.deep_attempts:
        return 1
    return 0
