"""Door-flip D1 routing tests (ADR-024 routing-split / ADR-025 deprecation).

These exercise the REAL bash via subprocess (no reimplementation):

  * _d_valid_dispatch_id   — the centralized id-safety guard
  * _d_is_staged_form      — staged (door) vs raw (legacy) classifier
  * cmd_dispatch routing   — door-ON staged -> dispatch_cli (door); door-ON raw -> REFUSED
                             per ADR-025 (neither the door, the bridge, nor legacy delivery is
                             invoked); a set retired key (ADR-106) -> refused with retired_key
  * dispatch_deliver.sh    — provider propagation to the door bridge (G1)
  * dispatch_bridge.py     — claude_code domain string canonicalizes to the claude lane (O1)

The door is the only route (ADR-106); the tests drive it with both retired keys unset.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
DISPATCH_SH = REPO_ROOT / "scripts" / "commands" / "dispatch.sh"
DELIVER_SH = REPO_ROOT / "scripts" / "lib" / "dispatch_deliver.sh"


# --------------------------------------------------------------------------- #
# _d_is_staged_form / _d_valid_dispatch_id — direct predicate unit tests
# --------------------------------------------------------------------------- #

def _predicate_preamble(dispatch_dir: Path) -> str:
    return (
        "set -euo pipefail\n"
        "log() { :; }\n"
        "err() { :; }\n"
        f"export VNX_DISPATCH_DIR='{dispatch_dir}'\n"
        f"source '{DISPATCH_SH}'\n"
    )


def _run_predicate(dispatch_dir: Path, fn: str, *args: str) -> int:
    """Source dispatch.sh and return the exit code of `fn args` (0/1)."""
    quoted = " ".join(f"'{a}'" for a in args)
    script = _predicate_preamble(dispatch_dir) + f"{fn} {quoted}\n"
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True).returncode


def _make_bundle(dispatch_dir: Path, pending_id: str) -> None:
    bundle = dispatch_dir / "pending" / pending_id
    bundle.mkdir(parents=True, exist_ok=True)
    (bundle / "dispatch-spec.json").write_text("{}", encoding="utf-8")


@pytest.fixture()
def dispatch_dir(tmp_path: Path) -> Path:
    d = tmp_path / "dispatches"
    (d / "pending").mkdir(parents=True)
    return d


# ---- _d_valid_dispatch_id -------------------------------------------------- #

@pytest.mark.parametrize("arg,expected", [
    ("20260624-foo-A", 0),       # canonical id -> valid
    ("foo.md", 0),               # .md is allowed by the regex (bundle-check disambiguates later)
    ("a", 0),                    # single safe char
    ("../foo", 1),               # path traversal -> rejected (slash)
    ("..", 1),                   # bare .. -> rejected
    ("foo/bar", 1),              # slash -> rejected
    ("foo..bar", 1),             # embedded .. -> rejected
    (".hidden", 1),              # leading '.' is not [A-Za-z0-9]
    ("", 1),                     # empty -> rejected
])
def test_valid_dispatch_id(dispatch_dir, arg, expected):
    assert _run_predicate(dispatch_dir, "_d_valid_dispatch_id", arg) == expected


# ---- _d_is_staged_form (0 = door/staged, 1 = legacy/raw) ------------------- #

def test_staged_spec_file_is_door(dispatch_dir):
    assert _run_predicate(dispatch_dir, "_d_is_staged_form", "--spec-file", "/abs/x.json") == 0


def test_staged_force_release_lock_is_door(dispatch_dir):
    assert _run_predicate(dispatch_dir, "_d_is_staged_form", "--force-release-lock") == 0


def test_help_is_door(dispatch_dir):
    assert _run_predicate(dispatch_dir, "_d_is_staged_form", "--help") == 0
    assert _run_predicate(dispatch_dir, "_d_is_staged_form", "-h") == 0


def test_no_positional_is_door(dispatch_dir):
    # No file given -> door owns the "requires" messaging.
    assert _run_predicate(dispatch_dir, "_d_is_staged_form") == 0
    assert _run_predicate(dispatch_dir, "_d_is_staged_form", "--dry-run") == 0


def test_pending_id_with_bundle_is_door(dispatch_dir):
    _make_bundle(dispatch_dir, "20260624-demo-A")
    assert _run_predicate(dispatch_dir, "_d_is_staged_form", "20260624-demo-A") == 0


def test_pending_id_ending_md_with_bundle_is_door(dispatch_dir):
    # A pending id may legally end in .md; the bundle check wins over the .md heuristic.
    _make_bundle(dispatch_dir, "weird.md")
    assert _run_predicate(dispatch_dir, "_d_is_staged_form", "weird.md") == 0


def test_raw_md_path_is_legacy(dispatch_dir):
    assert _run_predicate(dispatch_dir, "_d_is_staged_form", "/path/to/x.md") == 1
    assert _run_predicate(dispatch_dir, "_d_is_staged_form", "x.md") == 1


def test_bare_slug_without_bundle_is_legacy(dispatch_dir):
    assert _run_predicate(dispatch_dir, "_d_is_staged_form", "no-such-bundle") == 1


def test_collision_bundle_wins_under_door(dispatch_dir):
    # Both a bundle dir `foo` and a raw file `foo.md`: the bare slug `foo` has a bundle -> door.
    _make_bundle(dispatch_dir, "foo")
    (dispatch_dir / "pending" / "foo.md").write_text("[[TARGET:T1]]\n", encoding="utf-8")
    assert _run_predicate(dispatch_dir, "_d_is_staged_form", "foo") == 0


def test_overrides_on_pending_id_still_door(dispatch_dir):
    # value-taking flags are skipped; the bundle slug is still found -> door (then the door
    # itself rejects the override with a clear error — covered by the integration test).
    _make_bundle(dispatch_dir, "20260624-demo-A")
    assert _run_predicate(dispatch_dir, "_d_is_staged_form", "20260624-demo-A", "--terminal", "T2") == 0


def test_end_of_options_marks_next_positional(dispatch_dir):
    # `-- foo.md` -> foo.md is positional -> .md -> legacy.
    assert _run_predicate(dispatch_dir, "_d_is_staged_form", "--", "foo.md") == 1


def test_value_flag_missing_value_does_not_trip_set_u(dispatch_dir):
    # `--terminal` with no value at the end must not crash under set -u; no positional -> door.
    assert _run_predicate(dispatch_dir, "_d_is_staged_form", "--terminal") == 0


def test_traversal_token_is_legacy(dispatch_dir):
    # `..` / `../x` never reach a bundle path-join; classify as legacy.
    assert _run_predicate(dispatch_dir, "_d_is_staged_form", "..") == 1
    assert _run_predicate(dispatch_dir, "_d_is_staged_form", "../x") == 1


# --------------------------------------------------------------------------- #
# cmd_dispatch routing — door vs legacy delivery (stub-home pattern)
# --------------------------------------------------------------------------- #

_DOOR_STUB = (
    "import os, sys\n"
    'open(os.environ["VNX_DOOR_MARKER"], "w").write("\\0".join(sys.argv[1:]))\n'
)
_LANE_STUB = """#!/usr/bin/env python3
import os, sys, json
with open(os.environ["VNX_LANE_MARKER"], "w") as f:
    json.dump({{"lane": "{lane}", "argv": sys.argv[1:]}}, f)
sys.exit(0)
"""
_BRIDGE_STUB = (
    "#!/usr/bin/env python3\n"
    "import os, sys\n"
    'open(os.environ["VNX_BRIDGE_MARKER"], "w").write("hit")\n'
    "sys.exit(0)\n"
)


def _make_home(tmp_path: Path) -> dict:
    home = tmp_path / "home"
    lib = home / "scripts" / "lib"
    lib.mkdir(parents=True)
    (lib / "dispatch_cli.py").write_text(_DOOR_STUB, encoding="utf-8")
    (lib / "subprocess_dispatch.py").write_text(_LANE_STUB.format(lane="subprocess"), encoding="utf-8")
    (lib / "dispatch_bridge.py").write_text(_BRIDGE_STUB, encoding="utf-8")
    dispatch_dir = tmp_path / "dispatches"
    (dispatch_dir / "pending").mkdir(parents=True)
    return {
        "home": home,
        "dispatch_dir": dispatch_dir,
        "door_marker": tmp_path / "door.marker",
        "lane_marker": tmp_path / "lane.marker",
        "bridge_marker": tmp_path / "bridge.marker",
    }


def _run_cmd(env_paths: dict, *args: str, flag: str | None, legacy: str | None = None) -> subprocess.CompletedProcess:
    quoted = " ".join(f"'{a}'" for a in args)
    flag_line = f"export VNX_SINGLE_ENTRY_DISPATCH='{flag}'\n" if flag is not None else "unset VNX_SINGLE_ENTRY_DISPATCH\n"
    legacy_line = f"export VNX_DISPATCH_LEGACY='{legacy}'\n" if legacy is not None else ""
    script = f"""
set -u
log() {{ printf '%s\\n' "$*" >&2; }}
err() {{ printf 'ERR %s\\n' "$*" >&2; }}
export VNX_HOME='{env_paths["home"]}'
export VNX_DATA_DIR='{env_paths["home"]}/data'
export VNX_STATE_DIR='{env_paths["home"]}/data/state'
export VNX_DISPATCH_DIR='{env_paths["dispatch_dir"]}'
export VNX_DOOR_MARKER='{env_paths["door_marker"]}'
export VNX_LANE_MARKER='{env_paths["lane_marker"]}'
export VNX_BRIDGE_MARKER='{env_paths["bridge_marker"]}'
{flag_line}{legacy_line}source '{DISPATCH_SH}'
cmd_dispatch {quoted}
"""
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                          env={"PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"})


def _write_raw(env_paths: dict, name: str = "demo.md") -> Path:
    f = env_paths["dispatch_dir"] / "pending" / name
    f.write_text("[[TARGET:T1]]\nRole: backend-developer\nGate: G1\n\nDo it.\n", encoding="utf-8")
    return f


def test_door_on_staged_pending_id_hits_door(tmp_path):
    e = _make_home(tmp_path)
    _make_bundle_home = e["dispatch_dir"] / "pending" / "20260624-demo-A"
    _make_bundle_home.mkdir(parents=True)
    (_make_bundle_home / "dispatch-spec.json").write_text("{}", encoding="utf-8")
    r = _run_cmd(e, "20260624-demo-A", flag=None)
    assert r.returncode == 0, r.stderr
    assert e["door_marker"].exists(), "door (dispatch_cli.py) not invoked for a staged pending-id"
    assert "--spec-file" in e["door_marker"].read_text().split("\0")
    assert not e["lane_marker"].exists()
    assert not e["bridge_marker"].exists()


def test_door_on_raw_md_refused(tmp_path):
    # ADR-025 implemented: door-ON + a raw .md is REFUSED outright (exit != 0) instead of
    # falling through to the legacy lane. Neither the door, the bridge, nor the legacy
    # delivery lane is invoked.
    e = _make_home(tmp_path)
    raw = _write_raw(e)
    r = _run_cmd(e, str(raw), flag=None)
    assert r.returncode != 0, "raw .md must be refused under the door default"
    assert not e["door_marker"].exists(), "door wrongly invoked for raw .md"
    assert not e["bridge_marker"].exists(), "bridge wrongly invoked for raw .md (Option X1 violated)"
    assert not e["lane_marker"].exists(), "legacy delivery lane wrongly invoked for raw .md under door-ON"
    assert "ADR-025" in r.stderr, "refusal message must cite ADR-025"
    assert "stage" in r.stderr.lower(), "refusal message must tell the caller how to stage"


def test_door_on_raw_md_refused_even_with_adapter_flag(tmp_path):
    # Lane-precedence flags no longer rescue the raw form under the door default: refusal
    # happens before any adapter/lane resolution, regardless of --adapter.
    e = _make_home(tmp_path)
    raw = _write_raw(e)
    r = _run_cmd(e, str(raw), "--adapter", "subprocess", flag=None)
    assert r.returncode != 0, "raw .md with --adapter must still be refused under the door default"
    assert not e["lane_marker"].exists()
    assert not e["door_marker"].exists()
    assert not e["bridge_marker"].exists()


@pytest.mark.parametrize("flag,legacy", [(None, "1"), ("0", None), ("1", None)])
def test_retired_key_raw_md_refused(tmp_path, flag, legacy):
    # ADR-106: a set retired key no longer reaches the legacy lane; it refuses with retired_key
    # before any lane, the door or the bridge.
    e = _make_home(tmp_path)
    raw = _write_raw(e)
    r = _run_cmd(e, str(raw), flag=flag, legacy=legacy)
    assert r.returncode != 0
    assert "retired_key" in r.stderr
    assert not e["lane_marker"].exists()
    assert not e["door_marker"].exists()
    assert not e["bridge_marker"].exists()


def test_default_on_raw_md_refused(tmp_path):
    # Post-flip (ADR-025 implemented): unset VNX_SINGLE_ENTRY_DISPATCH resolves to the door
    # (default ON). A raw .md is now REFUSED per ADR-025 instead of falling through to legacy
    # delivery with a deprecation warning — the warn-then-remove window has closed.
    e = _make_home(tmp_path)
    raw = _write_raw(e)
    r = _run_cmd(e, str(raw), flag=None)  # unset -> default ON (post-flip)
    assert r.returncode != 0, "raw .md must be refused under the door default"
    assert not e["lane_marker"].exists()
    assert not e["door_marker"].exists()
    assert not e["bridge_marker"].exists()
    assert "ADR-025" in r.stderr


@pytest.mark.parametrize("args", [("20260624-demo-A",), ("--spec-file", "/tmp/x.json")],
                         ids=["pending-id", "spec-file"])
def test_retired_key_staged_form_refused(tmp_path, args):
    e = _make_home(tmp_path)
    bundle = e["dispatch_dir"] / "pending" / "20260624-demo-A"
    bundle.mkdir(parents=True)
    (bundle / "dispatch-spec.json").write_text("{}", encoding="utf-8")
    r = _run_cmd(e, *args, flag="1", legacy="1")
    assert r.returncode != 0
    assert "retired_key" in r.stderr
    assert not e["door_marker"].exists(), "door invoked despite a retired key"
    assert not e["lane_marker"].exists()


def test_door_on_help_renders_without_command_substitution(tmp_path):
    # Regression (kimi-gate): the door --help here-doc (cat <<HELP, unquoted) must not contain
    # backticks/$(...) — bash would command-substitute them when --help is shown, breaking the
    # help and opening an injection surface. Assert a clean render under door-ON.
    e = _make_home(tmp_path)
    r = _run_cmd(e, "--help", flag=None)
    assert r.returncode == 0, r.stderr
    out = r.stdout + r.stderr
    assert "Single-entry gate" in out
    assert "REFUSED" in out
    assert "ADR-025" in out
    for bad in ("command not found", "syntax error", "No such file"):
        assert bad not in out.lower(), f"help triggered shell evaluation: {bad!r} in output"


def test_door_on_pending_id_with_override_clear_error(tmp_path):
    e = _make_home(tmp_path)
    bundle = e["dispatch_dir"] / "pending" / "20260624-demo-A"
    bundle.mkdir(parents=True)
    (bundle / "dispatch-spec.json").write_text("{}", encoding="utf-8")
    r = _run_cmd(e, "20260624-demo-A", "--terminal", "T2", flag=None)
    assert r.returncode != 0
    assert "legacy raw-file override" in r.stderr, "clear-error for staged-id + override missing"
    assert not e["door_marker"].exists()


# --------------------------------------------------------------------------- #
# dispatch_deliver.sh — provider propagation (G1) + default-OFF regression
# --------------------------------------------------------------------------- #

def _run_deliver(tmp_path: Path, *call_args: str) -> subprocess.CompletedProcess:
    """Stub python3 to capture argv; source dispatch_deliver.sh; call _ddt_subprocess_delivery."""
    capture = tmp_path / "argv.txt"
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    real_py = shutil.which("python3") or "/usr/bin/python3"
    py = stub_dir / "python3"
    # Delegate any `python3 -c ...` to the REAL interpreter; capture argv only for the delivery call.
    py.write_text(
        "#!/usr/bin/env bash\n"
        f'if [ "$1" = "-c" ]; then exec "{real_py}" "$@"; fi\n'
        f'printf "%s\\n" "$@" > "{capture}"\nexit 0\n'
    )
    py.chmod(0o755)
    (tmp_path / "dispatch.md").write_text("[[TARGET:T2]]\n", encoding="utf-8")
    quoted = " ".join(f'"{a}"' for a in call_args)
    script = (
        f'export PATH="{stub_dir}:$PATH"\n'
        f'export VNX_DIR="{REPO_ROOT}"\n'
        "log() { :; }\n"
        "log_structured_failure() { :; }\n"
        "rc_release_on_failure() { :; }\n"
        "release_terminal_claim() { :; }\n"
        f'source "{DELIVER_SH}"\n'
        f"_ddt_subprocess_delivery {quoted}\n"
    )
    env = {k: v for k, v in os.environ.items() if k not in ("VNX_DISPATCH_LEGACY", "VNX_SINGLE_ENTRY_DISPATCH")}
    proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env)
    proc_argv = capture.read_text().splitlines() if capture.exists() else []
    return proc, proc_argv


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash required")
def test_deliver_door_on_forwards_provider_to_bridge(tmp_path):
    proc, argv = _run_deliver(
        tmp_path, "T2", "d-1", "PROMPT", "sonnet", f"{tmp_path}/dispatch.md", "test-engineer", "codex_cli",
    )
    assert proc.returncode == 0, proc.stderr
    assert any("dispatch_bridge.py" in a for a in argv), f"bridge not invoked under door-ON: {argv}"
    assert "--provider" in argv, f"--provider not forwarded to the bridge: {argv}"
    assert argv[argv.index("--provider") + 1] == "codex_cli"


# --------------------------------------------------------------------------- #
# dispatch_bridge.py — claude_code domain string canonicalizes (O1)
# --------------------------------------------------------------------------- #

def test_claude_code_canonicalizes_to_claude():
    import sys
    sys.path.insert(0, str(REPO_ROOT / "scripts" / "lib"))
    import dispatch_bridge
    # The real emitted domain strings from get_terminal_provider / vnx_init.
    assert dispatch_bridge._canonical_provider("claude_code").value == "claude"
    assert dispatch_bridge._canonical_provider("codex_cli").value == "codex"
    assert dispatch_bridge._canonical_provider("gemini_cli").value == "gemini"


# --------------------------------------------------------------------------- #
# Receipt-lane: the staged spec's provider is the lane determinant
# (dispatch_cli.py: is_claude_lane = spec.provider == Provider.CLAUDE -> claude_headless; else provider lane)
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("emitted,canonical", [
    ("claude_code", "claude"),   # -> claude_headless lane
    ("codex_cli", "codex"),      # -> provider lane (NOT the claude lane)
    ("gemini_cli", "gemini"),    # -> provider lane
])
def test_staged_spec_carries_canonical_provider_lane_determinant(tmp_path, emitted, canonical):
    import sys
    sys.path.insert(0, str(REPO_ROOT / "scripts" / "lib"))
    import dispatch_bridge
    spec_file = dispatch_bridge.stage_spec_bundle(
        instruction_text="do it",
        dispatch_id="20260624-lane-A", project_id="test-project",
        role="backend-developer",
        target_slot="T1",
        provider=emitted,
        data_dir=tmp_path,
    )
    payload = json.loads(spec_file.read_text(encoding="utf-8"))
    assert payload["provider"] == canonical, (
        f"provider '{emitted}' must canonicalize to '{canonical}' in the spec (the lane determinant)"
    )


def test_deliver_via_door_routes_to_bridge_under_default_on(tmp_path, monkeypatch):
    # Post-flip default ON: deliver_via_door routes the in-process callers (incl.
    # vnx_cli/commands/dispatch_agent.py) through the bridge, not the legacy callable.
    import sys
    sys.path.insert(0, str(REPO_ROOT / "scripts" / "lib"))
    import dispatch_bridge
    monkeypatch.delenv("VNX_SINGLE_ENTRY_DISPATCH", raising=False)
    monkeypatch.delenv("VNX_DISPATCH_LEGACY", raising=False)
    calls = {"bridge": 0, "legacy": 0}
    monkeypatch.setattr(dispatch_bridge, "bridge_dispatch", lambda **kw: calls.__setitem__("bridge", calls["bridge"] + 1) or 0)
    dispatch_bridge.deliver_via_door(
        lambda: calls.__setitem__("legacy", calls["legacy"] + 1) or True,
        instruction_text="x", dispatch_id="20260624-agent-A", target_slot="T1", role="agent",
    )
    assert calls["bridge"] == 1 and calls["legacy"] == 0, f"default-ON must route via the bridge: {calls}"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
