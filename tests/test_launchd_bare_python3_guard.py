"""No launchd job reaches a bare ``python3`` call (OI-2975).

Reads every template, takes each ``*.sh`` the job starts and follows what that
script sources or starts with ``bash``. Anything that cannot be read or found is a
finding. The three per-script tests run the real scripts in a tmp tree.
"""
from __future__ import annotations

import os
import plistlib
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from test_launchd_interpreter_pin import LAUNCHD_DIR, REPO, _shim, bare_python3_calls

# Script placeholders a template carries; the installer fills them in.
PLACEHOLDERS = {
    "__VNX_PIPELINE_SCRIPT__": "scripts/nightly_intelligence_pipeline.sh",
    "__VNX_PYTHON__": "",
    "__VNX_TRIGGER_SCRIPT__": "",
}
_STARTS = re.compile(
    r"(?:^|[;&|({]|\b(?:if|then|do|else|exec|nohup)\s|!\s)\s*(?:(?:source|(?:/bin/)?bash)\s|\.\s+(?=[\"'$/]|\S*\.sh))|\bbash\s+\""
    r"|^\s*(?:exec\s+|nohup\s+)?\"?\$\{?\w+\}?/[\w./-]+\.sh\b"  # started by its path
)
_SH = re.compile(r"[\w./-]+\.sh\b")
_VARIABLE = re.compile(r"(?:source|\.|bash)\s+\"?\$\{?(\w+)\}?\"?(?:\s|$)")


def _locate(root: Path, near: Path, token: str) -> Path | None:
    """The one file under ``root`` that ``token`` (its variable prefix cut off) names."""
    parts = [p for p in token.split("/") if p not in ("", ".", "..")]
    for cut in range(len(parts)):
        tail = Path(*parts[cut:])
        for base in (near, near.parent, root / "scripts", root):
            if (base / tail).is_file():
                return (base / tail).resolve()
    named = list((root / "scripts").rglob(parts[-1])) if parts else []
    return named[0].resolve() if len(named) == 1 else None


def _followed(root: Path, script: Path, text: str) -> tuple[list[Path], list[str]]:
    found, problems = [], []
    for number, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith("#") or not _STARTS.search(line):
            continue
        tokens = _SH.findall(line)
        variable = _VARIABLE.search(line)
        if variable and variable[1].endswith("_activate"):
            continue  # a venv's activate script, not a file of this tree
        if not tokens and variable:
            tokens = [t for v in re.findall(rf"^\s*{variable[1]}=(.*)$", text, re.M) for t in _SH.findall(v)]
        targets = [_locate(root, script.parent, t) for t in tokens]
        if not targets or None in targets:
            problems.append(f"{script.name}:{number}: cannot follow: {line.strip()}")
        found += [t for t in targets if t]
    return found, problems


def _template_starts(root: Path, template: Path) -> tuple[list[Path], list[str]]:
    try:
        args = plistlib.loads(template.read_bytes())["ProgramArguments"]
        words = [word for arg in args for word in arg.split()]
    except Exception as exc:  # every unreadable template is a finding, never a skip
        return [], [f"{template.name}: cannot read: {exc!r}"]
    problems = [f"{template.name}: bare python3: {a}" for a in args if bare_python3_calls(a)]
    scripts = []
    for word in words:
        if re.fullmatch(r"__\w+__", word):
            if word not in PLACEHOLDERS:
                problems.append(f"{template.name}: unknown placeholder {word}")
            word = PLACEHOLDERS.get(word, "")
        for token in _SH.findall(word):
            target = _locate(root, root / "scripts", token)
            if target:
                scripts.append(target)
            else:
                problems.append(f"{template.name}: cannot find {token}")
    return scripts, problems


def guard(root: Path) -> list[str]:
    templates = sorted((root / "scripts" / "launchd").glob("*.plist"))
    problems = [] if templates else [f"no templates under {root}"]
    queue: list[Path] = []
    for template in templates:
        scripts, found = _template_starts(root, template)
        queue += scripts
        problems += found
    seen: set[Path] = set()
    while queue:
        script = queue.pop()
        if script in seen:
            continue
        seen.add(script)
        try:
            text = script.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            problems.append(f"{script}: cannot read: {exc!r}")
            continue
        bare = set(bare_python3_calls(text))
        problems += [f"{script.name}:{n}: {l.strip()}" for n, l in enumerate(text.splitlines(), 1) if l.strip() in bare]
        more, found = _followed(root, script, text)
        queue += more
        problems += found
    return problems


def test_no_launchd_job_reaches_a_bare_python3() -> None:
    assert guard(REPO) == []


def _tree(tmp_path: Path, files: dict[str, str], *args: str) -> list[str]:
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8")
    strings = "".join(f"<string>{a}</string>" for a in args)
    (tmp_path / "scripts" / "launchd").mkdir(parents=True, exist_ok=True)
    (tmp_path / "scripts" / "launchd" / "job.plist").write_text(
        f'<plist version="1.0"><dict><key>ProgramArguments</key><array>{strings}</array></dict></plist>',
        encoding="utf-8",
    )
    return guard(tmp_path)


def test_the_guard_finds_a_bare_call_two_steps_away(tmp_path: Path) -> None:
    files = {
        "scripts/job.sh": 'source "$DIR/lib/one.sh"\n',
        "scripts/lib/one.sh": 'NEXT="$DIR/two.sh"\nbash "$NEXT" &\n',
        "scripts/lib/two.sh": "x=1\npython3 y.py\n",
    }

    assert _tree(tmp_path, files, "/bin/bash", "-c", "cd /r &amp;&amp; exec bash scripts/job.sh") == [
        "two.sh:2: python3 y.py"
    ]


def test_the_guard_follows_a_script_started_by_its_path(tmp_path: Path) -> None:
    files = {"scripts/job.sh": '    "$DIR/next.sh" >/dev/null 2>&1 &\n', "scripts/next.sh": "python3 y.py\n"}

    assert _tree(tmp_path, files, "scripts/job.sh") == ["next.sh:1: python3 y.py"]


@pytest.mark.parametrize(
    "body, args, expected",
    [
        ('source "$DIR/gone.sh"\n', ("scripts/job.sh",), "cannot follow"),
        ('source "$UNKNOWN"\n', ("scripts/job.sh",), "cannot follow"),
        ("", ("scripts/gone.sh",), "cannot find"),
        ("", ("__NEW_SCRIPT__",), "unknown placeholder"),
        ("", ("/usr/bin/env", "python3"), "bare python3"),
        ("", ("<broken",), "cannot read"),
    ],
)
def test_the_guard_fails_on_what_it_cannot_judge(tmp_path: Path, body: str, args: tuple, expected: str) -> None:
    problems = _tree(tmp_path, {"scripts/job.sh": body}, *args)

    assert len(problems) == 1 and expected in problems[0], problems


def _script_world(tmp_path: Path, name: str):
    """The real script in a tmp tree, a recording python3 first on PATH."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for folder in ("lib", "hooks"):
        (scripts / folder).symlink_to(REPO / "scripts" / folder)
    (scripts / name).write_text((REPO / "scripts" / name).read_text(encoding="utf-8"), encoding="utf-8")
    # no flock on a bare Mac, and one dashboard round is enough
    (scripts / "singleton_enforcer.sh").write_text("enforce_singleton() { :; }\n", encoding="utf-8")
    bare_log, picked_log = tmp_path / "bare.log", tmp_path / "picked.log"
    recbin = tmp_path / "recbin"
    # bin/vnx has to work: its own two calls go to a real interpreter and are not recorded
    own = "|".join(f'"{REPO}/scripts/{name}"' for name in ("config_cli.py", "lib/cli_invocations.py"))
    hand_over = f'case "${{1:-}}" in {own}) exec "{sys.executable}" "$@";; esac'
    _shim(recbin / "python3", "3.12.9", f'{hand_over}; echo "$*" >> "{bare_log}"; exit 1')
    _shim(recbin / "pgrep", "0", "exit 0")
    picked = _shim(tmp_path / "picked" / "python", "3.12.9", f'echo "$*" >> "{picked_log}"; echo "{{}}"')
    data = tmp_path / "data"
    (data / "state").mkdir(parents=True)
    env = {
        "HOME": str(tmp_path), "PATH": f"{recbin}{os.pathsep}{os.environ['PATH']}",
        "VNX_HOME": str(tmp_path), "VNX_PROJECT_ID": "guard-test", "VNX_DATA_DIR": str(data),
        "VNX_DATA_DIR_EXPLICIT": "1", "VNX_STATE_DIR": str(data / "state"),
    }
    return scripts / name, env, picked, bare_log, picked_log


def test_the_recorder_leaves_out_only_the_cli_of_bin_vnx(tmp_path: Path) -> None:
    _script, env, _picked, bare_log, _log = _script_world(tmp_path, "generate_valid_dashboard.sh")
    shim = str(tmp_path / "recbin" / "python3")

    def run(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run([shim, *args], capture_output=True, text=True, env=env, cwd=tmp_path, timeout=30)

    config = run(f"{REPO}/scripts/config_cli.py", "--help")
    assert config.returncode == 0 and "usage" in config.stdout, config.stdout + config.stderr
    assert run(f"{REPO}/scripts/lib/cli_invocations.py").returncode == 0
    assert not bare_log.exists(), bare_log.read_text()

    recorded = [
        "/r/scripts/config_cli.py get",
        "/r/scripts/lib/cli_invocations.py record",
        f"/r/scripts/other.py {REPO}/scripts/config_cli.py",
    ]
    for line in recorded:
        assert run(*line.split(" ")).returncode == 1
    assert bare_log.read_text(encoding="utf-8").splitlines() == recorded


def test_the_nightly_pipeline_leaves_the_bare_python3_unused(tmp_path: Path) -> None:
    script, env, picked, bare_log, picked_log = _script_world(tmp_path, "nightly_intelligence_pipeline.sh")
    env["VNX_HOOK_PINNED_PYTHON"] = str(picked)

    result = subprocess.run(["bash", str(script)], capture_output=True, text=True, env=env, cwd=tmp_path, timeout=60)

    assert "Pipeline complete" in result.stdout, result.stdout + result.stderr
    assert not bare_log.exists(), bare_log.read_text()
    assert "quality_db_init.py" in picked_log.read_text(encoding="utf-8")


def test_the_analyzer_keeps_a_given_interpreter(tmp_path: Path) -> None:
    script, env, picked, bare_log, picked_log = _script_world(tmp_path, "conversation_analyzer_nightly.sh")
    venv_log = tmp_path / "venv.log"
    _shim(tmp_path / ".venv" / "bin" / "python", "3.12.9", f'echo "$*" >> "{venv_log}"')
    env["VNX_PYTHON"] = str(picked)

    result = subprocess.run(["bash", str(script)], capture_output=True, text=True, env=env, cwd=tmp_path, timeout=60)

    deadline = time.monotonic() + 10  # the first phase runs in the background
    while not picked_log.is_file() and time.monotonic() < deadline:
        time.sleep(0.1)
    assert picked_log.is_file(), result.stdout + result.stderr
    assert "conversation_analyzer.py" in picked_log.read_text(encoding="utf-8")
    assert not venv_log.exists() and not bare_log.exists()


def test_the_dashboard_generator_leaves_the_bare_python3_unused(tmp_path: Path) -> None:
    script, env, picked, bare_log, picked_log = _script_world(tmp_path, "generate_valid_dashboard.sh")
    env["VNX_HOOK_PINNED_PYTHON"] = str(picked)
    proc = subprocess.Popen(
        ["bash", str(script)], env=env, cwd=tmp_path, start_new_session=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    dashboard = tmp_path / "data" / "state" / "dashboard_status.json"
    try:
        deadline = time.monotonic() + 40
        while not dashboard.exists() and time.monotonic() < deadline and proc.poll() is None:
            time.sleep(0.1)
    finally:
        os.killpg(proc.pid, 9)
        proc.wait(timeout=10)

    assert dashboard.exists(), "the dashboard never finished a round"
    assert not bare_log.exists(), bare_log.read_text()
    assert "canonical_state_views.py" in picked_log.read_text(encoding="utf-8")
