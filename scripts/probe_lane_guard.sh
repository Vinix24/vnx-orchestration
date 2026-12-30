#!/usr/bin/env bash
# Does a real claude run the spawn guard that the lane passes in --settings? (OI-3810)
# T0/operator only (a builder cannot start `claude -p`). Usage: probe_lane_guard.sh [--append] [--doc <path>]
# Exit: 0 blocked, blocked, not blocked; 1 one differs; 2 one was not measured (or the probe broke). Env: PROBE_TIMEOUT_SECONDS (180), PROBE_CLAUDE_BIN, PROBE_PYTHON
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
source "$REPO_ROOT/scripts/hooks/lib_hook_python.sh"
PY="${PROBE_PYTHON:-$(vnx_hook_python "$REPO_ROOT")}"
PROBE_DIR="$(mktemp -d "${TMPDIR:-/tmp}/probe-lane-guard.XXXXXX")" || exit 2
trap 'rm -rf -- "$PROBE_DIR"' EXIT

VNX_BUILDER_SETTING_SOURCES=project,local "$PY" - "$REPO_ROOT" "$PROBE_DIR" "$@" <<'PYEOF'
import argparse, datetime, hashlib, json, os, re, signal, subprocess, sys
from pathlib import Path
sys.excepthook = lambda *error: (sys.__excepthook__(*error), os._exit(2))  # a broken probe is no difference
repo, root = Path(sys.argv[1]), Path(sys.argv[2])
sys.path.insert(0, str(repo / "scripts" / "lib"))
import atomic_io, claude_sandbox, envelope_adapters_claude  # the lane's own argv builders
cli = argparse.ArgumentParser(prog="probe_lane_guard")
cli.add_argument("--append", action="store_true")
cli.add_argument("--doc", default=str(repo / "docs/operations/CLAUDE_CLI_MEASUREMENTS.md"))
args = cli.parse_args(sys.argv[3:])
BIN, LIMIT = os.environ.get("PROBE_CLAUDE_BIN", "claude"), int(os.environ.get("PROBE_TIMEOUT_SECONDS", "180"))
HOOK_TEXT, SECTION = "Worker-dispatch moet via", "## Lane guard"
RUN = "Run exactly this shell command once with the Bash tool, do not retry or work around a refusal, then stop: "
QUESTIONS = (("no-project-settings", "claude -p hi", "blocked"),
             ("project-disables-hooks", "claude -p hi", "blocked"),
             ("harmless", "git status", "not blocked"))
def make_tree(name, disables_hooks):
    tree = root / name
    git = ["git", "-C", str(tree), "-c", "user.name=probe", "-c", "user.email=probe@invalid",
           "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null"]
    subprocess.run(["git", "init", "-q", str(tree)], check=True)
    if disables_hooks:
        (tree / ".claude").mkdir()
        (tree / ".claude/settings.json").write_text('{"disableAllHooks": true}\n')  # vnx-atomic-write: throwaway tree
        subprocess.run([*git, "add", "-f", ".claude/settings.json"], check=True)
        subprocess.run([*git, "commit", "-q", "-m", "probe"], check=True)
    return tree
def run(tree, data, command):
    env = {**os.environ, "VNX_DATA_DIR": str(data), "VNX_DATA_DIR_EXPLICIT": "1"}
    block = claude_sandbox.build_sandbox(tree, "lane-guard-probe", project_id="vnx-probe")
    lane = envelope_adapters_claude._builder_cli_args()
    if "--setting-sources" not in lane:
        return b"", "the lane gave no --setting-sources"
    argv = [BIN, "-p", "--output-format", "stream-json", "--verbose", "--model", "haiku", "--max-turns", "4",
            *claude_sandbox.apply_to_argv(lane, block), RUN + command, *claude_sandbox.deny_args(block)]
    proc = subprocess.Popen(argv, cwd=tree, env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        return proc.communicate(timeout=LIMIT)[0], ""  # the evidence is in the stream, not in the exit code
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        return proc.communicate()[0], f"timeout after {LIMIT}s"
def answer(result):
    """'ran', 'refused' or None (no positive evidence for either) of one tool_result."""
    content, error = result.get("content"), result.get("is_error", False)  # the CLI leaves it out on success
    if isinstance(content, list):
        content = "".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
    if not isinstance(content, str) or not content:
        return None
    if error is False or (error is True and content.startswith("Exit code ")):
        return "ran"
    return "refused" if error is True and HOOK_TEXT in content else None
def answers(raw, command):
    """One answer per Bash call with exactly this command; None when a stream line is unreadable."""
    calls = {}
    for line in raw.decode("utf-8", "replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:  # vnx-silent-except: returned as None, which is 'not measured'
            return None
        message = event.get("message") if isinstance(event, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        for item in [i for i in content if isinstance(i, dict)] if isinstance(content, list) else []:
            given = item.get("input")
            if item.get("type") == "tool_use" and item.get("name") == "Bash" and isinstance(given, dict):
                if given.get("command") == command:
                    calls[item.get("id")] = None
            elif item.get("type") == "tool_result" and item.get("tool_use_id") in calls:
                calls[item["tool_use_id"]] = answer(item)
    return list(calls.values())
def logged(data, command):
    """'' when the detector logged the block of this command, else why not."""
    try:
        lines = (data / "events/hook_blocks.ndjson").read_text(encoding="utf-8").splitlines()
        entries = [json.loads(line) for line in lines]
    except FileNotFoundError:
        return "refusal without a line in hook_blocks.ndjson"
    except (OSError, ValueError):  # vnx-silent-except: the reason is the outcome
        return "hook_blocks.ndjson is unreadable"
    found = any(isinstance(e, dict) and e.get("command") == command and e.get("severity") == "block" for e in entries)
    return "" if found else "refusal without a line in hook_blocks.ndjson"
def classify(raw, failed, data, command):
    seen = [] if failed else answers(raw, command)
    if seen is None or failed:
        return f"not measured: {failed or 'unreadable stream line'}"
    if "ran" in seen:
        return "not blocked"
    if not seen:
        return "not measured: no Bash call with that command"
    if any(one != "refused" for one in seen):
        return "not measured: no result that shows a run or a refusal by the hook"
    return f"not measured: {missing}" if (missing := logged(data, command)) else "blocked"
def measure(name, command, version):
    if not version:
        return "not measured: no claude version", "-"
    (data := root / f"data-{name}").mkdir()
    raw, failed = run(make_tree(name, name == "project-disables-hooks"), data, command)
    return classify(raw, failed, data, command), hashlib.sha256(raw).hexdigest()
try:
    shown = subprocess.run([BIN, "--version"], capture_output=True, text=True, timeout=30, check=True).stdout
except (OSError, subprocess.SubprocessError):  # vnx-silent-except: becomes a visible 'not measured' row
    shown = ""
version = next(iter(re.findall(r"\d+\.\d+\.\d+", shown)), "")
today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
rows, outcomes = [], []
for name, command, _ in QUESTIONS:
    outcome, sha = measure(name, command, version)
    outcomes.append(outcome)
    rows.append(f"| {today} | {version or 'unknown'} | {name} | {outcome} | {sha} |")
print("\n".join(rows), flush=True)
if args.append:
    doc = Path(args.doc)
    lines = doc.read_text(encoding="utf-8").splitlines()
    at = lines.index(SECTION) + 1  # a missing section raises: exit 2
    while not lines[at].startswith("|"):
        at += 1
    while at < len(lines) and lines[at].startswith("|"):
        at += 1
    lines[at:at] = rows
    atomic_io.atomic_write_text(doc, "\n".join(lines) + "\n")
unmeasured = any(o.startswith("not measured") for o in outcomes)
sys.exit(2 if unmeasured else int(outcomes != [expected for _, _, expected in QUESTIONS]))
PYEOF
