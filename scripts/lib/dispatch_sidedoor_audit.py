#!/usr/bin/env python3
"""dispatch_sidedoor_audit.py — reproducible exhaustiveness gate for PR-12.

The single-entry flip (PR-11) is only safe if EVERY dispatch-delivery path routes through
the door. "We wired the N callers" is an assertion; this is the proof (review finding:
exhaustiveness must be verified, not asserted). It scans for files that invoke a lane script
as a DELIVERY path and reports any that are not on the audited allowlist — so a NEW direct
caller trips the gate before the flag is ever flipped.

It already earned its keep: the static scan caught `dispatch-agent.sh` and `dispatch.sh` as
delivery callers the bridge docstring's "4 callers" missed.

Classifier notes (why it is reproducible, not hand-waved):
  * lines inside docstrings/comments are skipped (triple-quote tracking) — a module that only
    *mentions* a lane in its docstring is not a caller (that was the over-flag in v1).
  * the door (`dispatch_cli.py`) and the lane scripts themselves are excluded — they reference
    the lanes legitimately; the bridge is the SANCTIONED path.
  * benchmarks + provider-spawn machinery are excluded — test harnesses / provider_dispatch's
    own internals, not production delivery side-doors.

Three delivery states (DOOR_ROUTED_CALLERS / OPEN_SIDE_DOORS / unaudited):
  (a) door-routed (handled), (b) known open side door (loud, override-gated),
  (c) unaudited (fails). See FAIL_ON_OPEN_SIDEDOOR + VNX_OVERRIDE_SIDEDOOR.

Run standalone:  python3 scripts/lib/dispatch_sidedoor_audit.py   (exit 1 if a new caller appears)
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Set

_LANES = ("subprocess_dispatch", "provider_dispatch")

# NOTE ON REACH: these patterns catch literal lane-script filename references in spawn/exec
# contexts and direct delivery-function calls. A FULLY dynamic construction (e.g. a lane name
# assembled from fragments, or an `importlib.import_module` / `__import__` caller) is out of
# static-regex reach by design. The runtime pretooluse spawn-guard hooks are the enforcing
# backstop for those; this static scan is the audit-surface ledger for the reachable shapes.
#
# Real DELIVERY invocations (not a docstring mention): the lane script named in a spawn/exec
# context, or a delivery-function CALL. Comment/docstring lines are skipped before matching.
_DELIVERY_PATTERNS = [
    re.compile(r"(subprocess_dispatch|provider_dispatch)\.py"),
    re.compile(r"\bdeliver_with_recovery\s*\("),
    re.compile(r"\b[A-Za-z_]*(provider_dispatch|pd)\.main\s*\("),
]

# G5: the raw receipt-bypass primitive. A NON-INTERACTIVE claude spawn (`claude -p` /
# `claude --print`) delivers work WITHOUT a governance receipt. Interactive `claude` (the
# sanctioned subscription lane) is NOT matched, and provider_mix lists like ["claude","claude"]
# carry no -p/--print flag so they are NOT matched. The flag need NOT sit adjacent to `claude`:
# `["claude", "--model", m, "--print", p]` and `claude --model opus --print` are caught too
# (a trivially-reordered argv must not evade an exhaustiveness gate — codex G5-2). Patterns run on
# the file's code-only text (docstrings/comments stripped) so multi-line argv lists match.
# NOTE ON REACH: these patterns catch literal argv lists, shell command lines, and the split
# binary/args config idiom below. A FULLY dynamic construction (e.g. a binary name assembled from
# fragments, or flags read from an untyped external source) is out of static-regex reach — the
# runtime pretooluse hooks (`scripts/hooks/pretooluse_block_raw_claude_spawn.sh`) are the enforcing
# backstop for those; this static scan is the audit-surface ledger for the reachable shapes.
_RAW_CLAUDE_PATTERNS = [
    # Python argv list containing a "claude" element AND a standalone "-p"/"--print" element before
    # the list closes — claude need NOT be first (a `["timeout","3s","claude","-p"]` wrapper is caught
    # too — codex G5-8). `[^\]]*?` spans newlines but never crosses `]`, so both tokens belong to the
    # SAME list, and the flag must be a whole quoted token (so "--print-config" or a -p inside a string
    # value does NOT match, and a bare ["claude"] provider_mix with no flag does NOT match).
    re.compile(r"""\[[^\]]*?["']claude["'][^\]]*?["'](?:-p|--print)["']"""),
    # Shell: `claude` followed by a -p/--print flag anywhere later on the same command line.
    re.compile(r"\bclaude\b[^\n]*?\s(?:-p|--print)\b"),
    # OI-2660: a shell spawn through a variable binary (`"$CLAUDE_BIN" -p ...`, `exec "${CLAUDE_CLI}"
    # --print`) has no literal word `claude`, so the pattern above misses it. The variable name must
    # contain CLAUDE and must sit in COMMAND position (line start, or after `;` `&` `|` `` ` `` `$(`,
    # `exec `, `timeout <arg> `): a variable that is only an ARGUMENT (`mkdir -p "$CLAUDE_CONFIG_DIR/x"`,
    # `cp -p "$CLAUDE_MD" dst`) is not the binary being run and must not match.
    re.compile(
        r"""(?:^|[;&|`]|\$\()[ \t]*(?:exec[ \t]+|timeout[ \t]+\S+[ \t]+)?["']?"""
        r"""\$(?:\{[A-Za-z0-9_]*CLAUDE[A-Za-z0-9_]*\}|[A-Za-z0-9_]*CLAUDE[A-Za-z0-9_]*)"""
        r"""[^\n]*?[ \t](?:-p|--print)\b""",
        re.MULTILINE,
    ),
    # Split binary/args construction: a CLI-config dict `"binary": "claude"` whose argv is assembled
    # elsewhere (headless_adapter builds `cmd = [binary] + args` with args carrying --print). A literal
    # argv/shell regex can't see the assembled command, so match the config idiom directly (codex G5-6).
    re.compile(r"""["']binary["']\s*:\s*["']claude["']"""),
]

# OI-1220: an argparse `help=` value is DOCUMENTATION, not a spawn. A `claude -p` mention
# inside help prose (e.g. the `--allow-headless` flag's "opt into the claude_headless lane
# (claude -p)" text) must not trip the scan, while a real argv list or subprocess call
# elsewhere still must. This is finer than the G5-8 "never line-suppress a quoted string"
# rule: a `help=` string is a documentation binding (argparse renders it, nothing executes
# it), whereas `subprocess.run("claude -p", shell=True)` is an executable string and stays
# matched because it is not bound to `help=`. Two shapes are blanked: a bare literal
# (`help="..."` / `help='...'` / triple-quoted) and a parenthesized group of adjacent
# literals (`help=("..." "...")`, possibly multi-line). The group arm tolerates one level
# of nested parens so prose like `("... (claude -p). ...")` is blanked whole instead of
# stopping at the first `)`.
_HELP_LITERAL_RE = re.compile(
    r"""\bhelp\s*=\s*
        (?:
            \( (?P<group> [^()]* (?: \( [^()]* \) [^()]* )* ) \)
            | (?P<q>["']{1,3}) (?P<lit> .*? ) (?P=q)
        )
    """,
    re.VERBOSE | re.DOTALL,
)

# Audited NON-delivery raw-claude callers: haiku/deepseek classifiers, weekly digest, headless
# T0 orchestration, conversation analysis, benchmark/replay harnesses. A scanned file outside
# this set that spawns `claude -p` is a NEW receipt-bypass side door and fails the gate until
# audited here (or routed via a governed lane).
KNOWN_RAW_CLAUDE_CALLERS = frozenset({
    # read-only measurement probe (OI-2660: found through its `"$CLAUDE_BIN" -p` variable binary):
    # measures whether `claude -p` without --bare still authenticates on the own account. Only the
    # operator or T0 runs it; delivers no work and no receipt-obligated output (see its header).
    "scripts/probe_claude_cli.sh",
    # read-only measurement probe (OI-3810): spawns claude -p to measure whether a real claude runs
    # the spawn guard that the lane passes in --settings. Only the operator or T0 runs it; delivers
    # no work and writes no receipt-obligated output (see its header).
    "scripts/probe_lane_guard.sh",
    # read-only measurement probe: spawns claude -p to measure the mcp__ tool surface of a SCOPED
    # session. That surface is only observable from inside a session; `claude mcp list` reads the
    # stored config and demonstrably ignores the scoping flags, so it measures configuration, not
    # the session. Delivers no work and produces no receipt-obligated output.
    "scripts/analysis/mcp_namespace_probe.py",
    # read-only measurement probe of agents-als-map fase 1 (cells A to H of ADR-050): spawns
    # claude -p to measure the parent CLAUDE.md, the projects memory, the write-scope hook and the
    # bare lanes. Only the operator or T0 runs it; the pretooluse_block_raw_claude_spawn.sh hook
    # blocks it for builders. Delivers no work and writes no receipt-obligated output, only its
    # NDJSON cells.
    "scripts/probe_agent_layout.sh",
    # read-only measurement probe of agent-skill-discovery-binding (cells C1, C2, C3a, C3b of R7):
    # spawns claude -p and codex exec in a throwaway git tree to measure whether a materialised
    # skill is discovered. Only the operator runs it (VNX_PROBE_OPERATOR=1, the probe's own
    # operator_gate) and the pretooluse_block_raw_claude_spawn.sh hook blocks a raw spawn for
    # builders. Delivers no work and writes no receipt-obligated output, only its NDJSON cells.
    "scripts/probe_agent_skill_discovery.sh",
    "scripts/conversation_analyzer/deep_analyzer.py",
    "scripts/f39/replay_harness/single_replay.py",
    "scripts/headless_trigger.py",
    "scripts/lib/classifier_providers/deepseek_provider.py",
    "scripts/lib/classifier_providers/haiku_provider.py",
    "scripts/lib/llm_decision_router.py",
    "scripts/lib/report_classifier.py",
    "scripts/lib/headless_adapter.py",             # the GOVERNED headless lane's spawner (binary=claude + --print args) — receipt-producing, NOT a bypass
    "scripts/lib/subprocess_adapter.py",           # the GOVERNED subprocess lane's spawner — emits receipts, NOT a bypass
    "scripts/lib/t0_decision_summarizer.py",       # haiku T0 decision-log summarizer (non-delivery)
    "scripts/llm_benchmark.py",
    "scripts/weekly_digest.py",
    # benchmark harnesses — spawn claude to BENCHMARK it, not to deliver governed work (codex G5-3):
    "scripts/benchmark/judge_quality.py",
    "scripts/benchmark/field-tests/runners/scorer.py",
    "scripts/benchmark/field-tests/runners/harvest_t6_reviews.py",
    # audited MENTION-only (the pattern trips on prose/keyword text, not an executable spawn) — kept
    # in the allowlist rather than line-suppressed, so a REAL spawn added here still matches (codex G5-8):
    "scripts/lib/vnx_tag_vocabulary.py",           # "claude -p" appears as a keyword-taxonomy string literal
    # "claude -p" is a codex probe prompt that must be refused: this module spawns `codex exec`, never
    # claude, and a fake `claude` first on PATH shadows the real one. Only T0 runs it, outside the sandbox.
    "scripts/lib/adapters/codex_guard_live_test.py",
})

_EXCLUDE_SUBSTR = (
    "/subprocess_dispatch_internals/",  # the lane's own internals
    "/dispatch_bridge.py",              # the SANCTIONED door bridge
    "/dispatch_cli.py",                 # the door — calls the lanes legitimately
    "/dispatch_sidedoor_audit.py",      # this auditor
    "/__pycache__/",
    "/hooks/pretooluse_",               # guard hooks that BLOCK raw spawns (enforcement)
    "/lane_adapter.py",                 # benchmark adapter
    "/benchmark/", "/benchmarks/",      # benchmark harnesses test the lanes directly
    "/provider_spawns/", "/providers/", # provider_dispatch's own spawn machinery
    "/check_no_file_derived_data_paths.py",  # path-guard: holds lane/path literals as DETECTION patterns, never delivers (OI-898)
)
_EXCLUDE_BASENAMES = {f"{n}.py" for n in _LANES}

# G5: the raw scan does NOT inherit the delivery `_EXCLUDE_SUBSTR` — that hides benchmark harnesses
# and lane machinery, but a raw `claude -p` spawn ANYWHERE is worth auditing for exhaustiveness
# (codex G5-3: silent /benchmark/ inheritance suppressed 3 real spawns). The raw scan excludes ONLY
# non-spawns: compiled caches, the guard hooks that DETECT the primitive (they hold the pattern but
# never spawn), and this auditor itself. Every real spawn — production auxiliary, benchmark harness,
# sanctioned lane spawner — is AUDITED in KNOWN_RAW_CLAUDE_CALLERS instead of hidden.
_RAW_SCAN_EXCLUDE_SUBSTR = (
    "/__pycache__/",
    "/hooks/pretooluse_",           # guards that DETECT raw spawns (hold the pattern, do not spawn)
    "/dispatch_sidedoor_audit.py",  # this auditor (holds the patterns as source)
    "/process_cleanup.py",          # process-hygiene scanner: holds claude -p/--print as DETECTION patterns to hunt forbidden spawns, never spawns (#1029)
)

# ── The delivery-caller ledger: THREE states, not two ──────────────────────
# A scanned file that invokes a lane script lands in exactly one bucket:
#
#   (a) DOOR_ROUTED_CALLERS — the invocation routes through the door
#       (dispatch_bridge.deliver_via_door). Handled: no finding, no noise.
#   (b) OPEN_SIDE_DOORS     — a KNOWN open side door: it calls a lane directly
#       (NOT through the door) and is tracked until closed. A finding (loud),
#       carrying structured fields the watcher reads: owner, closure, tracking.
#   (c) everything else found — UNAUDITED: a NEW side door; the watcher FAILS.
#
# The old single frozenset conflated (a) and (b): a known open side door was
# "known" and therefore exempt — the watcher could never fail on exactly the
# defect it exists to catch. (a) and (b) now live in different structures.

# (a) Audited delivery callers that route THROUGH the door. Each invocation the
# scan flags here is a sanctioned deliver_via_door path (the door bridge wraps a
# legacy deliver_with_recovery lambda as the fallback), so no finding.
DOOR_ROUTED_CALLERS = frozenset({
    "scripts/lib/pool_worker_runner.py",
    "scripts/lib/headless_dispatch_daemon.py",
    "scripts/lib/adapters/claude_adapter.py",
    "vnx_cli/commands/dispatch_agent.py",     # packaged CLI; routes through deliver_via_door (flip-PR F3)
})

# (b) Known OPEN side doors. Structured records, not bare paths: the watcher
# reports each by name with owner + closure + tracking. A comment is NOT a
# closure condition — these fields are the auditable ledger the watcher reads.
# Deel 2 closes plan_gate_panel.py (routes it through the door) in the SAME PR
# that flips FAIL_ON_OPEN_SIDEDOOR, so main never goes red between the two.
OPEN_SIDE_DOORS: "tuple[dict[str, str], ...]" = (
    {
        "path": "scripts/lib/plan_gate_panel.py",
        "owner": "T0 (orchestrator)",
        "closure": "route plan_gate_panel.py through deliver_via_door; then drop it from OPEN_SIDE_DOORS",
        "tracking": "deel 2 (plan_gate_panel.py door de deur)",
    },
)

# ── Fail switch + operator override ────────────────────────────────────────
# Deel 2 (route plan_gate_panel.py through the door) flips this to True in the
# SAME PR that closes the open side door. Until then bucket (b) reports loudly
# but never fails the watcher — main stays green between this PR and deel 2.
# The switch is fully implemented and test-proven here; only its value is off.
FAIL_ON_OPEN_SIDEDOOR = False

# Operator override, in the house style of VNX_OVERRIDE_WORKER_CLAUDE
# (scripts/lib/dispatch_cli.py): an explicit per-run env flag PLUS a non-empty
# audit reason. The flag is INERT without the reason — a flag with no reason
# never lets a bypass through (blocking refusal). The override only ever
# softens a bucket-(b) fail (a known open side door); it never softens an
# unaudited (c) caller.
SIDEDOOR_OVERRIDE_ENV = "VNX_OVERRIDE_SIDEDOOR"
SIDEDOOR_OVERRIDE_REASON_ENV = "VNX_OVERRIDE_SIDEDOOR_REASON"


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent.parent


def _code_lines(text: str):
    """Yield code lines, skipping comment lines and lines inside triple-quoted blocks."""
    in_doc = False
    quote = ""
    for line in text.splitlines():
        s = line.strip()
        if in_doc:
            if quote in line:
                in_doc = False
            continue
        if s.startswith("#"):
            continue
        # skip one-line docstrings as well as opening docstrings
        is_doc = False
        for q in ('"""', "'''"):
            if s.startswith(q):
                if line.count(q) == 1:
                    in_doc, quote = True, q
                is_doc = True
                break
        if is_doc:
            continue
        yield line


def _blank_help_literals(text: str) -> str:
    """Return `text` with `help=`-bound string literals blanked (newlines preserved).

    Applied by the raw-claude scan so a flag's help prose is not read as the invocation of
    the primitive it documents (OI-1220).
    """

    def _blank(match: "re.Match[str]") -> str:
        return "\n".join(" " * len(line) for line in match.group(0).split("\n"))

    return _HELP_LITERAL_RE.sub(_blank, text)


def scan_delivery_callers(root: Path | None = None) -> Set[str]:
    """Return repo-relative paths of files that invoke a lane script as a delivery path."""
    root = root or _repo_root()
    callers: Set[str] = set()
    for base in ("scripts", "bin", "vnx_cli"):  # vnx_cli: the packaged CLI ships dispatch entrypoints too (codex flip-PR F3)
        for path in (root / base).rglob("*"):
            if not path.is_file() or path.suffix not in (".py", ".sh"):
                continue
            rel = path.relative_to(root).as_posix()
            if any(s in f"/{rel}" for s in _EXCLUDE_SUBSTR) or path.name in _EXCLUDE_BASENAMES:
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for line in _code_lines(text):
                if any(p.search(line) for p in _DELIVERY_PATTERNS):
                    callers.add(rel)
                    break
    return callers


def _raw_scannable(path: Path) -> bool:
    """A file is scannable if it is a .py/.sh source OR an extensionless shebang script (e.g. bin/vnx
    — an entry point that can spawn claude too; codex G5-7 flagged the extensionless blind spot)."""
    if path.suffix in (".py", ".sh"):
        return True
    if path.suffix == "":
        try:
            with path.open("rb") as fh:
                return fh.read(2) == b"#!"
        except OSError:
            return False
    return False


def scan_raw_claude_spawns(root: Path | None = None) -> Set[str]:
    """Return repo-relative paths of files that spawn a raw `claude -p`/`--print` (receipt bypass)."""
    root = root or _repo_root()
    callers: Set[str] = set()
    for base in ("scripts", "bin", "vnx_cli"):
        for path in (root / base).rglob("*"):
            if not path.is_file() or not _raw_scannable(path):
                continue
            rel = path.relative_to(root).as_posix()
            # NB: unlike the delivery scan, the raw scan does NOT skip lane-script basenames — a raw
            # `claude -p` added to a lane script must still be audited, not hidden (codex G5-4).
            if any(s in f"/{rel}" for s in _RAW_SCAN_EXCLUDE_SUBSTR):
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            # Join code-only lines so a multi-line argv list is matchable as one blob; the argv
            # pattern is bounded by `]` and the shell pattern by `\n`, so joining is safe. Files that
            # only MENTION the primitive (a "claude -p" keyword literal, help text) still match — they
            # are AUDITED in KNOWN_RAW_CLAUDE_CALLERS, not line-suppressed: suppressing a quoted
            # "claude -p" would also hide a real `subprocess.run("claude -p", shell=True)` (codex G5-8).
            # The one exception is a `help=`-bound string (argparse documentation): it is blanked by
            # `_blank_help_literals`, because a help string is never executed, whereas an executable
            # string spawn is never bound to `help=` (OI-1220).
            code_text = _blank_help_literals("\n".join(_code_lines(text)))
            if any(p.search(code_text) for p in _RAW_CLAUDE_PATTERNS):
                callers.add(rel)
    return callers


def audit(root: Path | None = None) -> dict:
    """Return delivery-caller and raw-claude spawn scan results.

    `unaudited` or `raw_claude_unaudited` non-empty = a NEW side door = gate
    fails. `open_side_doors` is the (b) bucket: known open side doors that are
    still found by the scan, each carrying owner/closure/tracking.
    """
    found = scan_delivery_callers(root)
    raw = scan_raw_claude_spawns(root)
    door_routed = set(DOOR_ROUTED_CALLERS)
    open_side_door_paths = {entry["path"] for entry in OPEN_SIDE_DOORS}
    open_side_doors = [entry for entry in OPEN_SIDE_DOORS if entry["path"] in found]
    return {
        "found": found,
        "door_routed": found & door_routed,
        "open_side_doors": open_side_doors,
        "unaudited": found - door_routed - open_side_door_paths,
        "raw_claude_known": set(KNOWN_RAW_CLAUDE_CALLERS),
        "raw_claude_found": raw,
        "raw_claude_unaudited": raw - KNOWN_RAW_CLAUDE_CALLERS,
    }


def _default_ledger_path() -> Path:
    """Resolve the default sidedoor-override ledger location (lazy — only when
    recording/reading, never at import). VNX_DATA_DIR wins; otherwise the
    canonical resolver (project-scoped ~/.vnx-data/<project>), mirroring the
    escalation log's data-dir rule (t0_escalations_log.py).
    """
    vnx_data = os.environ.get("VNX_DATA_DIR")
    if vnx_data:
        return Path(vnx_data).expanduser().resolve() / "state" / "sidedoor_overrides.ndjson"
    from vnx_paths import resolve_paths  # noqa: PLC0415
    return Path(resolve_paths()["VNX_DATA_DIR"]) / "state" / "sidedoor_overrides.ndjson"


def record_sidedoor_overrides(
    records: "list[dict[str, Any]]",
    ledger_path: "Path | None" = None,
) -> Path:
    """Append sidedoor-override records to the NDJSON ledger (flock-guarded).

    Returns the ledger path written. Each record is appended under an exclusive
    fcntl.flock so concurrent CI/operator runs cannot interleave lines. A
    failed write propagates — an override that is not recorded is never
    silently allowed (an override without a trace is a side door with a form).
    """
    path = ledger_path or _default_ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    for record in records:
        line = json.dumps(record, separators=(",", ":"), sort_keys=True) + "\n"
        with open(path, "a", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                fh.write(line)
                fh.flush()
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    return path


def read_sidedoor_overrides(ledger_path: "Path | None" = None) -> "list[dict[str, Any]]":
    """Read the sidedoor-override ledger back (torn-tail-safe, via ndjson_io)."""
    from ndjson_io import iter_ndjson  # noqa: PLC0415
    return list(iter_ndjson(ledger_path or _default_ledger_path()))


def decide_sidedoor_failure(
    open_side_doors: "list[dict[str, str]]",
    *,
    fail_on_open_sidedoor: bool,
    override_flag: bool,
    override_reason: str,
) -> "tuple[bool, list[dict[str, Any]]]":
    """Decide the bucket-(b) outcome. Returns (should_fail, override_records).

    * open_side_doors non-empty and the fail switch off → no fail (this PR's
      main state: loud report, exit 0).
    * fail switch on and no override → fail (the red run).
    * fail switch on and override flag set but reason empty → fail (the flag is
      INERT without a reason; blocking refusal).
    * fail switch on and override flag + non-empty reason → no fail, and one
      override record per open side door is returned for the caller to persist
      (the bypass is recorded, never silently allowed).
    """
    if not open_side_doors:
        return False, []
    if not fail_on_open_sidedoor:
        return False, []
    if not override_flag:
        return True, []
    if not override_reason:
        return True, []
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    records = [
        {
            "timestamp": now,
            "reason": override_reason,
            "path": entry["path"],
            "owner": entry.get("owner"),
            "closure": entry.get("closure"),
            "tracking": entry.get("tracking"),
        }
        for entry in open_side_doors
    ]
    return False, records


def main(
    *,
    fail_on_open_sidedoor: "bool | None" = None,
    override_flag: "bool | None" = None,
    override_reason: "str | None" = None,
    ledger_path: "Path | None" = None,
) -> int:
    """Run the side-door audit and return the process exit code.

    The four knobs default to process state (module constant + env) so CI and
    the standalone CLI behave unchanged; they are injectable so tests can drive
    the fail switch and override without touching the environment.
    """
    if fail_on_open_sidedoor is None:
        fail_on_open_sidedoor = FAIL_ON_OPEN_SIDEDOOR
    if override_flag is None:
        override_flag = os.environ.get(SIDEDOOR_OVERRIDE_ENV) == "1"
    if override_reason is None:
        override_reason = (os.environ.get(SIDEDOOR_OVERRIDE_REASON_ENV) or "").strip()

    result = audit()
    print(f"delivery callers found: {len(result['found'])}")
    for c in sorted(result["found"]):
        flag = "  [UNAUDITED — new side door]" if c in result["unaudited"] else ""
        print(f"  {c}{flag}")

    # Bucket (b): known OPEN side doors — reported loudly, by name, with owner
    # and closure condition, whether or not the fail switch is on.
    for entry in result["open_side_doors"]:
        print(
            f"  [KNOWN OPEN SIDE DOOR] {entry['path']} — owner: {entry['owner']}; "
            f"closure: {entry['closure']}; tracking: {entry['tracking']}",
            file=sys.stderr,
        )

    print(f"\nraw claude -p/--print spawns found: {len(result['raw_claude_found'])}")
    for c in sorted(result["raw_claude_found"]):
        flag = "  [UNAUDITED — new receipt-bypass side door]" if c in result["raw_claude_unaudited"] else ""
        print(f"  {c}{flag}")

    fail = False
    if result["unaudited"]:
        print(f"\nFAIL: {len(result['unaudited'])} unaudited delivery caller(s); audit + wire "
              "through dispatch_bridge.", file=sys.stderr)
        fail = True
    if result["raw_claude_unaudited"]:
        print(f"\nFAIL: {len(result['raw_claude_unaudited'])} unaudited raw claude -p/--print spawn(s); "
              "route via a governed lane (provider_dispatch) or audit here.", file=sys.stderr)
        fail = True

    # Bucket (b) fail switch + operator override.
    open_side_doors = result["open_side_doors"]
    bucket_b_fail, override_records = decide_sidedoor_failure(
        open_side_doors,
        fail_on_open_sidedoor=fail_on_open_sidedoor,
        override_flag=override_flag,
        override_reason=override_reason,
    )
    if bucket_b_fail:
        if override_flag and not override_reason:
            print(
                f"\nFAIL: {SIDEDOOR_OVERRIDE_ENV}=1 is set but "
                f"{SIDEDOOR_OVERRIDE_REASON_ENV} is empty/absent — the override is "
                "inert without an audit reason. Refusing (blocking).",
                file=sys.stderr,
            )
        else:
            print(
                f"\nFAIL: {len(open_side_doors)} known open side door(s) and the fail "
                f"switch is ON. Set {SIDEDOOR_OVERRIDE_ENV}=1 + "
                f"{SIDEDOOR_OVERRIDE_REASON_ENV} to bypass, or close the side door.",
                file=sys.stderr,
            )
        fail = True
    elif override_records:
        written = record_sidedoor_overrides(override_records, ledger_path)
        print(
            f"\noverride applied: {len(override_records)} open side door(s) bypassed — "
            f"recorded to {written} (reason: {override_reason})",
        )

    if fail:
        return 1
    if open_side_doors:
        note = "override applied — bypass recorded above" if fail_on_open_sidedoor else "fail switch OFF — not failing in this PR"
        print(f"\nOK: no unaudited delivery callers and no unaudited raw claude spawns. "
              f"{len(open_side_doors)} known open side door(s) reported above ({note}).")
    else:
        print("\nOK: no unaudited delivery callers and no unaudited raw claude spawns — exhaustiveness holds.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
