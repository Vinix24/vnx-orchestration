"""Tests for scripts/hooks/pretooluse_t0_no_subagents.py.

Dispatch-ID: 20260924-t0-geen-subagents-en-rol-alarm

T0 orchestrates and never builds, and a Claude Code subagent started from T0
leaves no dispatch, no report and no receipt. The rule lived only in
role-orchestrator.md, so a T0 that did not load that file had no rule at all
(SEOcrawler_v2: 280 Agent calls in 13 T0 transcripts, measured 24-09).

The hook turns the rule into policy. What these tests pin, and why each one
exists:

1. It denies BOTH tool names. The subagent tool is ``Agent`` in current Claude
   Code (448 calls, zero ``Task`` in 143 real T0 transcripts) and ``Task`` in
   older ones. The T0 enforcer SEOcrawler_v2 already carried blocked only
   ``Task``, so it stopped nothing.
2. It denies in the form Claude Code honours on PreToolUse,
   ``hookSpecificOutput.permissionDecision``. That enforcer also exited 1, a
   non-blocking error, and read the tool name from an environment variable
   instead of the payload.
3. It fires for T0 ONLY. Project settings apply to every session in a repo,
   headless workers included, so a hook that also caught a worker would break
   dispatches. T0 is recognised by the session's cwd AND by the launch
   directory encoded in transcript_path, because the current cwd is not stable
   (3 of 143 real T0 sessions also carry the operator's home directory as cwd).
4. Other tools are left completely alone.
5. The three settings templates ship it, the merge engine writes it into a
   project without touching the project's own settings, and the command string
   that lands on disk actually works when executed.

Isolation: nothing here reads or writes the real ``~/.claude``, a real project's
settings or the central store. Every subprocess runs with HOME pointed at a tmp
dir, and every project is a tmp_path.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable, List, Tuple

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts" / "lib"))

import t0_subagent_block

sys.path.insert(0, str(REPO_ROOT / "scripts" / "hooks"))
from pretooluse_t0_no_subagents import BLOCKED_TOOLS

HOOK = REPO_ROOT / "scripts" / "hooks" / "pretooluse_t0_no_subagents.py"
HOOK_REL = "scripts/hooks/pretooluse_t0_no_subagents.py"
SHIM_NAME = "vnx_hook_shim.sh"
# What the merge engine imports from scripts/lib to render the template (OI-2117 item e).
MERGE_LIB_DEPS = ["scripts/lib/hook_coverage.py", "scripts/lib/t0_subagent_block.py",
                  "scripts/lib/guard_install.py", "scripts/lib/atomic_swap.py"]
SHELLS = [shell for shell in ("bash", "dash") if shutil.which(shell)]
TEMPLATES = REPO_ROOT / "templates"
VNX_KEYS_TMPL = TEMPLATES / "settings_vnx_keys.json.tmpl"
INIT_DEFAULT_J2 = TEMPLATES / "init" / "default" / "settings.json.j2"
INIT_MINIMAL_J2 = TEMPLATES / "init" / "minimal" / "settings.json.j2"

DENY_MESSAGE = "T0 gebruikt geen subagents: stage een dispatch via `vnx dispatch`"

# Launch directory of a real T0 session, as Claude Code encodes it for the
# transcript path (every non-alphanumeric character becomes "-").
T0_CWD = "/Users/someone/Development/proj/.claude/terminals/T0"
T0_TRANSCRIPT = "/Users/someone/.claude/projects/-Users-someone-Development-proj--claude-terminals-T0/abc.jsonl"

WORKER_CWD = "/Users/someone/Development/proj/.vnx-data/worktrees/dispatch-20260924-x"
WORKER_TRANSCRIPT = (
    "/Users/someone/.claude/projects/"
    "-Users-someone-Development-proj--vnx-data-worktrees-dispatch-20260924-x/abc.jsonl"
)


def _payload(tool: str, cwd: str | None, transcript: str | None) -> str:
    body: dict = {"tool_name": tool, "tool_input": {"prompt": "do a thing"}, "session_id": "s-1"}
    if cwd is not None:
        body["cwd"] = cwd
    if transcript is not None:
        body["transcript_path"] = transcript
    return json.dumps(body)


def _isolated_env(tmp_path: Path) -> dict:
    """No VNX_* and no PYTHONPATH: a copied install must work on what it ships, not on a
    checkout an operator's shell happens to put on the import path."""
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    session = {"PYTHONPATH", "CLAUDE_ROLE", "CLAUDE_CODE_ENTRYPOINT"}
    env = {k: v for k, v in os.environ.items() if not k.startswith("VNX_") and k not in session}
    env["HOME"] = str(home)
    return env


def _run_hook(payload: str, tmp_path: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(HOOK)],
        input=payload,
        capture_output=True,
        text=True,
        env=_isolated_env(tmp_path),
        timeout=10,
    )


def _assert_denied(result: subprocess.CompletedProcess) -> None:
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    decision = out["hookSpecificOutput"]
    assert decision["hookEventName"] == "PreToolUse"
    assert decision["permissionDecision"] == "deny"
    assert decision["permissionDecisionReason"] == DENY_MESSAGE
    assert "decision" not in out, "the flat deprecated form must not be emitted"


def _assert_untouched(result: subprocess.CompletedProcess) -> None:
    assert result.returncode == 0, result.stderr
    assert result.stdout == "", f"the hook must stay silent, it printed: {result.stdout!r}"


# ── the block, in a T0 session ────────────────────────────────────────────────


@pytest.mark.parametrize("tool", ["Agent", "Task"])
def test_t0_session_is_denied_for_both_tool_names(tool, tmp_path):
    _assert_denied(_run_hook(_payload(tool, T0_CWD, T0_TRANSCRIPT), tmp_path))


def test_t0_recognised_by_cwd_alone(tmp_path):
    _assert_denied(_run_hook(_payload("Agent", T0_CWD, None), tmp_path))


def test_t0_recognised_below_the_terminal_dir(tmp_path):
    _assert_denied(_run_hook(_payload("Agent", T0_CWD + "/scratch/deeper", None), tmp_path))


def test_t0_still_denied_after_the_cwd_drifted_out_of_the_terminal_dir(tmp_path):
    """3 of 143 real T0 sessions also carry /Users/<user> as cwd. The launch
    directory in transcript_path is what keeps that moment closed."""
    _assert_denied(_run_hook(_payload("Agent", "/Users/someone", T0_TRANSCRIPT), tmp_path))


def test_t0_recognised_by_transcript_alone(tmp_path):
    _assert_denied(_run_hook(_payload("Task", None, T0_TRANSCRIPT), tmp_path))


def test_deny_output_is_a_single_json_object_on_stdout(tmp_path):
    result = _run_hook(_payload("Agent", T0_CWD, T0_TRANSCRIPT), tmp_path)
    assert result.stdout.count("\n") == 1 and result.stdout.endswith("\n")
    assert result.stderr == ""


# ── the hook must not touch anything that is not T0 ──────────────────────────


@pytest.mark.parametrize("tool", ["Agent", "Task"])
@pytest.mark.parametrize(
    "cwd, transcript",
    [
        pytest.param(WORKER_CWD, WORKER_TRANSCRIPT, id="headless-worker-worktree"),
        pytest.param("/Users/someone/Development/proj", "/Users/someone/.claude/projects/-Users-someone-Development-proj/a.jsonl", id="project-root"),
        pytest.param("/Users/someone/Development/proj/.claude/terminals/T1", "/Users/someone/.claude/projects/-Users-someone-Development-proj--claude-terminals-T1/a.jsonl", id="T1-terminal"),
        pytest.param("/Users/someone/Development/proj/.claude/terminals/T2", None, id="T2-terminal-cwd-only"),
        pytest.param("/Users/someone/Development/proj/.claude/terminals/T3", None, id="T3-terminal-cwd-only"),
        pytest.param(
            "/private/tmp/claude-501/-Users-someone-Development-proj--claude-terminals-T0/6da8164a/scratchpad/hooktest-a",
            "/Users/someone/.claude/projects/-private-tmp-claude-501--Users-someone-Development-proj--claude-terminals-T0-6da8164a-scratchpad-hooktest-a/a.jsonl",
            id="scratch-session-T0-started-from-its-scratchpad",
        ),
        pytest.param("/Users/someone/Development/T0", None, id="a-dir-called-T0-outside-terminals"),
        pytest.param("/Users/someone/Development/proj/.claude/terminals/T0x", None, id="T0x-is-not-T0"),
        pytest.param("/Users/someone/Development/proj/terminals/T0", None, id="terminals-T0-without-dot-claude"),
    ],
)
def test_non_t0_session_is_left_alone(tool, cwd, transcript, tmp_path):
    _assert_untouched(_run_hook(_payload(tool, cwd, transcript), tmp_path))


def test_payload_without_cwd_and_transcript_is_left_alone(tmp_path):
    _assert_untouched(_run_hook(_payload("Agent", None, None), tmp_path))


# ── other tools are never touched, not even in T0 ────────────────────────────


@pytest.mark.parametrize(
    "tool",
    [
        "Bash", "Read", "Edit", "Write", "Grep", "Glob", "Skill", "SendMessage", "Monitor",
        # Same word, different tools: background tasks and their todo list. The
        # matcher in settings must not sweep these in, and neither may the hook.
        "TaskCreate", "TaskUpdate", "TaskStop", "TaskOutput", "ListAgents",
        "mcp__supabase__execute_sql",
    ],
)
def test_other_tools_in_t0_are_left_alone(tool, tmp_path):
    _assert_untouched(_run_hook(_payload(tool, T0_CWD, T0_TRANSCRIPT), tmp_path))


@pytest.mark.parametrize(
    "raw",
    ["", "   \n", "not json at all", "[]", "null", '"Agent"', "42", '{"tool_input": {}}'],
)
def test_input_that_is_not_a_tool_call_payload_is_left_alone(raw, tmp_path):
    _assert_untouched(_run_hook(raw, tmp_path))


def test_a_non_string_cwd_or_transcript_does_not_crash_the_hook(tmp_path):
    payload = json.dumps({"tool_name": "Agent", "cwd": 5, "transcript_path": ["x"]})
    _assert_untouched(_run_hook(payload, tmp_path))


# ── shipping: the three templates ─────────────────────────────────────────────


def _render_vnx_keys(engine_root: Path, project_root: Path) -> dict:
    scripts_dir = REPO_ROOT / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    import vnx_settings_merge

    return vnx_settings_merge.load_template(str(engine_root), str(project_root))


def _render_j2(path: Path) -> Callable[[Path, Path], dict]:
    def _render(engine_root: Path, project_root: Path) -> dict:
        from jinja2 import Environment, FileSystemLoader, StrictUndefined

        env = Environment(
            loader=FileSystemLoader(str(path.parent)),
            undefined=StrictUndefined,
            keep_trailing_newline=True,
        )
        rendered = env.get_template(path.name).render(
            project_name=project_root.name,
            project_id="guard-project",
            vnx_version="0.0.0-test",
            engine_root=str(engine_root),
        )
        return json.loads(rendered)

    return _render


SETTINGS_TEMPLATES: List[Tuple[str, Callable[[Path, Path], dict]]] = [
    ("settings_vnx_keys.json.tmpl", _render_vnx_keys),
    ("init/default/settings.json.j2", _render_j2(INIT_DEFAULT_J2)),
    ("init/minimal/settings.json.j2", _render_j2(INIT_MINIMAL_J2)),
]
TEMPLATE_IDS = [label for label, _ in SETTINGS_TEMPLATES]


def _guard_groups(settings: dict) -> List[dict]:
    """PreToolUse groups that register this hook."""
    return [
        group
        for group in (settings.get("hooks") or {}).get("PreToolUse", [])
        if any(HOOK.name in str(h.get("command") or "") for h in group.get("hooks", []))
    ]


def _guard_command(settings: dict) -> str:
    groups = _guard_groups(settings)
    assert len(groups) == 1, f"expected exactly one group registering the T0 subagent block, got {groups!r}"
    commands = [h["command"] for h in groups[0]["hooks"] if h.get("type") == "command"]
    assert len(commands) == 1, commands
    return commands[0]


def _elsewhere(tmp_path: Path) -> Path:
    """A directory outside any project: where a drifted T0 cwd ends up (the operator's home)."""
    path = tmp_path / "operator-home"
    path.mkdir(exist_ok=True)
    return path


def _run_command(command: str, payload: str, tmp_path: Path, *, shell: str = "bash",
                 path: str | None = None, extra: dict | None = None) -> subprocess.CompletedProcess:
    """Run a registered command the way Claude Code does, from a cwd outside any project:
    the command must decide on the payload alone."""
    env = {**_isolated_env(tmp_path), **(extra or {})}
    if path is not None:
        env["PATH"] = path
    return subprocess.run(
        [shutil.which(shell), "-c", command],
        input=payload,
        capture_output=True,
        text=True,
        env=env,
        cwd=_elsewhere(tmp_path),
        timeout=10,
    )


@pytest.mark.parametrize("render", [r for _, r in SETTINGS_TEMPLATES], ids=TEMPLATE_IDS)
def test_every_template_registers_the_block_for_both_tool_names(render, tmp_path):
    settings = render(REPO_ROOT, tmp_path / "project")
    (group,) = _guard_groups(settings)
    tools = set(group["matcher"].split("|"))
    assert {"Agent", "Task"} <= tools, group["matcher"]
    assert "TaskCreate" not in tools and "Bash" not in tools


@pytest.mark.parametrize("render", [r for _, r in SETTINGS_TEMPLATES], ids=TEMPLATE_IDS)
def test_every_template_keeps_the_existing_bash_guard(render, tmp_path):
    """The new group must sit next to the raw-spawn guard, not replace it."""
    settings = render(REPO_ROOT, tmp_path / "project")
    matchers = [g["matcher"] for g in settings["hooks"]["PreToolUse"]]
    assert "Bash" in matchers and any("Agent" in m for m in matchers)


@pytest.mark.parametrize("render", [r for _, r in SETTINGS_TEMPLATES], ids=TEMPLATE_IDS)
def test_the_rendered_command_points_at_a_file_that_exists(render, tmp_path):
    """The block starts the entry itself, in the command ``t0_subagent_block`` renders, and
    not through the shim: the shim's cwd rule would undo the hook's own T0 detection."""
    command = _guard_command(render(REPO_ROOT, tmp_path / "project"))
    assert command == t0_subagent_block.registered_command(str(REPO_ROOT))
    assert SHIM_NAME not in command
    assert f'f="{REPO_ROOT / HOOK_REL}"' in command
    assert (REPO_ROOT / HOOK_REL).is_file()
    assert "{{" not in command


@pytest.mark.parametrize("render", [r for _, r in SETTINGS_TEMPLATES], ids=TEMPLATE_IDS)
def test_the_rendered_command_denies_in_t0_and_stays_silent_for_a_worker(render, tmp_path):
    """Executes the exact string that lands in a project's settings.json, with
    its own quoting, so a template that renders to a dead command is caught."""
    command = _guard_command(render(REPO_ROOT, tmp_path / "project"))

    _assert_denied(_run_command(command, _payload("Agent", T0_CWD, T0_TRANSCRIPT), tmp_path))
    _assert_untouched(_run_command(command, _payload("Agent", WORKER_CWD, WORKER_TRANSCRIPT), tmp_path))
    _assert_untouched(_run_command(command, _payload("Bash", T0_CWD, T0_TRANSCRIPT), tmp_path))


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("render", [r for _, r in SETTINGS_TEMPLATES], ids=TEMPLATE_IDS)
def test_a_t0_whose_cwd_left_the_project_is_still_denied(render, shell, tmp_path):
    """codex on #2078: through the shim, a T0 transcript with a cwd outside the project got
    exit 0 and no output, while the hook itself denied. 3 of 143 real T0 sessions carried the
    operator's home as cwd. The registered command, run from that cwd, must deny."""
    command = _guard_command(render(REPO_ROOT, tmp_path / "project"))
    drifted = str(_elsewhere(tmp_path))
    for tool in ("Agent", "Task"):
        _assert_denied(_run_command(command, _payload(tool, drifted, T0_TRANSCRIPT), tmp_path,
                                    shell=shell))
    _assert_untouched(_run_command(command, _payload("Agent", drifted, WORKER_TRANSCRIPT),
                                   tmp_path, shell=shell))


def _install_without_the_entry(tmp_path: Path) -> Path:
    """An install root carrying the template but not the hook entry (a rollback, a bad copy)."""
    root = tmp_path / "install-without-entry"
    (root / "templates").mkdir(parents=True)
    shutil.copy(VNX_KEYS_TMPL, root / "templates" / VNX_KEYS_TMPL.name)
    return root


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("render", [r for _, r in SETTINGS_TEMPLATES], ids=TEMPLATE_IDS)
def test_a_missing_entry_exits_1_and_names_the_path(render, shell, tmp_path):
    """Exit 2 on PreToolUse would block every Agent call in every session; a missing entry
    must be a named, non-blocking error."""
    root = _install_without_the_entry(tmp_path)
    command = _guard_command(render(root, tmp_path / "project"))
    result = _run_command(command, _payload("Agent", T0_CWD, T0_TRANSCRIPT), tmp_path, shell=shell)
    assert result.returncode == 1, (result.returncode, result.stderr)
    assert f"vnx: hook entry missing: {root / HOOK_REL}" in result.stderr
    assert result.stdout == ""


def _fake_entry(tmp_path: Path, body: str, mode: int = 0o644) -> Path:
    root = tmp_path / "fake-install"
    hooks = root / "scripts" / "hooks"
    hooks.mkdir(parents=True, exist_ok=True)
    (hooks / HOOK.name).write_text(body, encoding="utf-8")
    os.chmod(hooks / HOOK.name, mode)
    return root


def _path_without_python(tmp_path: Path) -> str:
    bin_dir = tmp_path / "bin-without-python"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "sh").symlink_to(shutil.which("sh"))
    return str(bin_dir)


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("case", ["entry-exits-2", "entry-unreadable", "no-python3", "entry-crashes"])
def test_no_failure_of_the_registered_command_exits_2(case, shell, tmp_path):
    """Every failure maps to exit 1: an entry that exits 2 itself, one python cannot open
    (python3 exits 2, as for an entry removed between the test and the start), no python3 on
    PATH (127), an entry that raises."""
    if case == "entry-unreadable" and os.geteuid() == 0:
        pytest.skip("root reads a mode-000 file")
    bodies = {"entry-exits-2": "import sys; sys.exit(2)\n", "entry-unreadable": "print('x')\n",
              "no-python3": "print('x')\n", "entry-crashes": "raise RuntimeError('boom')\n"}
    root = _fake_entry(tmp_path, bodies[case], 0o000 if case == "entry-unreadable" else 0o644)
    command = t0_subagent_block.registered_command(str(root))
    path = _path_without_python(tmp_path) if case == "no-python3" else None
    result = _run_command(command, _payload("Agent", T0_CWD, T0_TRANSCRIPT), tmp_path,
                          shell=shell, path=path)
    os.chmod(root / HOOK_REL, 0o644)
    assert result.returncode == 1, (case, shell, result.returncode, result.stderr)


# ── shipping: regen-settings --merge on a tmp project ────────────────────────


def _git_init(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "tester"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "init"], cwd=path, check=True)
    return path.resolve()


def _make_install(tmp_path: Path, *, with_hook: bool = False) -> Path:
    """A standalone install carrying exactly what `vnx regen-settings` touches.
    The hook script is only shipped along when the test executes the generated
    command: the merge itself never opens it."""
    install = _git_init(tmp_path / "vnx-install")
    files = [
        "bin/vnx",
        "scripts/lib/vnx_paths.sh",
        "scripts/commands/regen_settings.sh",
        "scripts/vnx_settings_merge.py",
        "templates/settings_vnx_keys.json.tmpl",
        *MERGE_LIB_DEPS,
    ]
    if with_hook:
        files += [HOOK_REL, "scripts/lib/actor_class.py"]
    for rel in files:
        dest = install / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO_ROOT / rel, dest)
    os.chmod(install / "bin" / "vnx", 0o755)
    (install / ".vnx-install-mode").write_text("central\n", encoding="utf-8")
    return install


def _regen_merge(install: Path, project: Path, tmp_path: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(install / "bin" / "vnx"), "regen-settings", "--merge", "--no-backup"],
        cwd=project,
        env=_isolated_env(tmp_path),
        capture_output=True,
        text=True,
        timeout=60,
    )


USER_SETTINGS = {
    "model": "opus",
    "env": {"MY_PROJECT_VAR": "keep-me"},
    "permissions": {
        "allow": ["Bash(make *)"],
        "ask": ["Bash(git push*)"],
        "additionalDirectories": ["../shared"],
    },
    "statusLine": {"type": "command", "command": "echo status"},
}


def test_regen_merge_writes_the_block_and_keeps_the_projects_own_settings(tmp_path):
    install = _make_install(tmp_path)
    project = _git_init(tmp_path / "project")
    settings_path = project / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text(json.dumps(USER_SETTINGS), encoding="utf-8")

    result = _regen_merge(install, project, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr

    merged = json.loads(settings_path.read_text(encoding="utf-8"))

    # the block is there, pointing into the install, for both tool names
    (group,) = _guard_groups(merged)
    assert {"Agent", "Task"} <= set(group["matcher"].split("|"))
    assert _guard_command(merged) == t0_subagent_block.registered_command(str(install))

    # the project's own settings survived the merge
    assert merged["model"] == "opus"
    assert merged["statusLine"] == USER_SETTINGS["statusLine"]
    assert merged["env"]["MY_PROJECT_VAR"] == "keep-me"
    assert "Bash(make *)" in merged["permissions"]["allow"]
    assert merged["permissions"]["ask"] == ["Bash(git push*)"]
    assert merged["permissions"]["additionalDirectories"] == ["../shared"]


def test_regen_merge_is_idempotent_for_the_block(tmp_path):
    install = _make_install(tmp_path)
    project = _git_init(tmp_path / "project")
    for _ in range(2):
        result = _regen_merge(install, project, tmp_path)
        assert result.returncode == 0, result.stdout + result.stderr
    merged = json.loads((project / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert len(_guard_groups(merged)) == 1


def test_the_generated_settings_command_blocks_t0_and_spares_a_worker(tmp_path):
    install = _make_install(tmp_path, with_hook=True)
    project = _git_init(tmp_path / "project")
    assert _regen_merge(install, project, tmp_path).returncode == 0
    merged = json.loads((project / ".claude" / "settings.json").read_text(encoding="utf-8"))
    command = _guard_command(merged)

    t0_cwd = str(project / ".claude" / "terminals" / "T0")
    _assert_denied(_run_command(command, _payload("Agent", t0_cwd, None), tmp_path))
    _assert_untouched(_run_command(command, _payload("Agent", str(project), None), tmp_path))


# ── a T0 launched in the project root: CLAUDE_ROLE ───────────────────────────

ROOT_CWD = "/Users/someone/Development/proj"
ROOT_TRANSCRIPT = "/Users/someone/.claude/projects/-Users-someone-Development-proj/a.jsonl"


def _run_in_root(tool: str, tmp_path: Path, extra: dict) -> subprocess.CompletedProcess:
    command = _guard_command(_render_vnx_keys(REPO_ROOT, tmp_path / "project"))
    return _run_command(command, _payload(tool, ROOT_CWD, ROOT_TRANSCRIPT), tmp_path, extra=extra)


@pytest.mark.parametrize("role", ["orchestrator", "  Orchestrator "])
@pytest.mark.parametrize("tool", sorted(BLOCKED_TOOLS))
def test_orchestrator_in_the_project_root_is_denied(tool, role, tmp_path):
    extra = {"CLAUDE_ROLE": role, "CLAUDE_CODE_ENTRYPOINT": "cli"}
    _assert_denied(_run_in_root(tool, tmp_path, extra))


@pytest.mark.parametrize("extra", [{}, {"CLAUDE_ROLE": ""}, {"CLAUDE_ROLE": "backend-developer"}])
def test_project_root_without_the_orchestrator_role_is_left_alone(extra, tmp_path):
    _assert_untouched(_run_in_root("Agent", tmp_path, extra))


@pytest.mark.parametrize("marker", [
    {"VNX_CURRENT_DISPATCH_ID": "d-1"},
    {"VNX_DISPATCH_ID": "d-1"},
    {"VNX_WORKER_SCOPED": "1"},
    {"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"},
])
def test_a_builder_that_inherited_the_role_is_left_alone(marker, tmp_path):
    _assert_untouched(_run_in_root("Agent", tmp_path, {"CLAUDE_ROLE": "orchestrator", **marker}))
