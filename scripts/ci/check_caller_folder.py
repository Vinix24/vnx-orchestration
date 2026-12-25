#!/usr/bin/env python3
"""CI check: a tracked shell file starts no Python that imports from the folder of the caller (OI-3639).

Rule 1, `empty-place`: `PYTHONPATH="x:$PYTHONPATH"` or `"x:${PYTHONPATH:-}"` ends in a colon when the variable is
empty, and Python reads the empty place as the current folder. Write `"x${PYTHONPATH:+:$PYTHONPATH}"`.
Rule 2, `safe-path`: `python -m` and `python -c` put the current folder in front by themselves. Write
`PYTHONSAFEPATH=1` in front of the call (an older python3 stops on the flag `-P` and ignores the variable).

`tests` folders and comment lines are left out. BASELINE holds the files with older calls that rule 2 does not read
yet: take a name out when its calls are repaired, add none.
Exit 0 when nothing is found, 1 with file and line for each finding, 2 when the tree cannot be read.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

EMPTY_PLACE = re.compile(r"(?<!\+):\$\{?PYTHONPATH\b")
PYTHON_CALL = re.compile(
    r"""(?:\bpython[\d.]*|\$\{?\w*(?:PY|py)\w*(?::-[^}]*)?\}?)["']?(?P<flags>(?:\s+-[A-Za-z]+)*?)\s+-[A-Za-z]*[mc](?![\w-])""")
COMMAND_START = re.compile(r"[|;&(`]")
PRINTED = {"  vnx status --json | python3 -m json.tool"}  # a line of a help text, not a call
BASELINE = frozenset("""
hooks/git/commit-msg hooks/sessionstart.sh hooks/vnx_rotate.sh install-central.sh scripts/aggregator/refresh_loop.sh scripts/ci/impact_shadow_step.sh
scripts/ci/pip_install_smoke.sh scripts/ci_trace_token_check.sh scripts/commands/merge_preflight.sh scripts/commands/pause.sh
scripts/commands/registry.sh scripts/commands/resume.sh scripts/commands/t0_role_audit.sh scripts/guardrails/check_route.sh
scripts/hooks/path_parity_check.sh scripts/hooks/pretooluse_block_raw_claude_spawn.sh scripts/hooks/session_reconcile_autoclose.sh
scripts/hooks/session_reconcile_cleanup.sh scripts/hooks/stop_report_hook.sh scripts/install_nightly_crons.sh scripts/launchd/reload_plist.sh
scripts/lib/receipt_processor/rp_dispatch.sh scripts/lib/receipt_processor/rp_end_line.sh scripts/lib/receipt_processor/rp_extract.sh
scripts/lib/receipt_processor/rp_pattern.sh scripts/nightly_intelligence_pipeline.sh scripts/probe_agent_layout.sh
scripts/probe_agent_skill_discovery.sh scripts/receipt_processor.sh scripts/setup/install_local_gemma.sh scripts/setup_multi_model_skills.sh
scripts/t0_rotate_spawn.sh scripts/test_wheel_install.sh scripts/vnx_worktree_merge_data.sh
""".split())


def findings(name: str, text: str) -> list[tuple[int, str]]:
    """(line, rule) for each finding; a command that goes on after a backslash is read as one."""
    found, lines, number = [], text.split("\n"), 0
    while number < len(lines):
        start, command = number + 1, lines[number]
        number += 1
        if command.lstrip().startswith("#") or command in PRINTED:
            continue
        while command.endswith("\\") and number < len(lines):
            command = command[:-1] + lines[number]
            number += 1
        if EMPTY_PLACE.search(command):
            found.append((start, "empty-place"))
        if name not in BASELINE and any(
                "I" not in call["flags"]  # -I leaves the current folder out as well
                and "PYTHONSAFEPATH=1 " not in COMMAND_START.split(command[:call.start()])[-1]
                for call in PYTHON_CALL.finditer(command)):
            found.append((start, "safe-path"))
    return found


def shell_files(root: Path) -> dict[str, str]:
    """Name and text of each tracked shell file outside a `tests` folder."""
    listed = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], capture_output=True, text=True, check=True)
    texts = {}
    for name in filter(None, listed.stdout.split("\0")):
        path = root / name
        if "tests" in Path(name).parts or path.is_symlink() or not path.is_file():
            continue
        data = path.read_bytes()
        if name.endswith(".sh") or re.match(rb"#!.*\b(ba|z)?sh\b", data):
            texts[name] = data.decode("utf-8", errors="replace")
    if not texts:
        raise ValueError(f"no tracked shell file under {root}")
    return texts


def main(argv: list[str]) -> int:
    root = Path(argv[1]) if len(argv) > 1 else Path(__file__).resolve().parents[2]
    try:
        texts = shell_files(root)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"check_caller_folder: the tree cannot be read: {exc}", file=sys.stderr)
        return 2
    found = [f"{name}:{line}: {rule}" for name, text in texts.items() for line, rule in findings(name, text)]
    print("\n".join(found) or f"OK: {len(texts)} shell files")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
