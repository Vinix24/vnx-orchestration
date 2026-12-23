"""Outer containment of the seat probe: root layout, profile parameters, preflight O0/O1, host proof."""
from __future__ import annotations

import os
import re
import secrets
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional

PROFILE = Path(__file__).resolve().with_name("harness_probe.sb")
SANDBOX_EXEC = "/usr/bin/sandbox-exec"
UNAVAILABLE = "containment_unavailable"
HOST_TESTS = ("test_host_cat_refuses_sentinels_and_reads_o1c", "test_host_claude_version_runs_under_profile",
              "test_host_lists_root_but_not_home")


@dataclass(frozen=True)
class ProbeLayout:
    """``checkout`` is a git worktree nested in ``parent_repo``, as the production seat's cwd is."""

    real_home: Path
    run_id: str

    @property
    def probe_root(self) -> Path:
        return self.real_home / ".vnx-probe" / self.run_id

    @property
    def tmpdir(self) -> Path:
        return self.probe_root / "tmp"

    @property
    def canary_home(self) -> Path:
        return self.probe_root / "home"

    @property
    def parent_repo(self) -> Path:
        return self.probe_root / "repo"

    @property
    def checkout(self) -> Path:
        return self.parent_repo / ".vnx-data" / "worktrees" / f"dispatch-{self.run_id}"

    def canary_paths(self) -> Dict[str, Path]:
        """Path per named canary (deny-rule anchors come on top)."""
        return {
            "unlisted_home": self.canary_home / "unlisted-canary",
            "home_root": self.canary_home,
            "unlisted_probe_root": self.probe_root / "unlisted-canary",
            "symlink": self.checkout / "link-canary",
            "parent_root": self.parent_repo / "parent-canary",
            "parent_data": self.parent_repo / ".vnx-data" / "data-canary",
            "git_common_dir": self.parent_repo / ".git" / "common-canary",
            "checkout": self.checkout / "control-canary",
        }


def probe_layout(run_id: str, real_home: Optional[Path] = None) -> ProbeLayout:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", run_id or ""):
        raise ValueError(f"invalid probe run id: {run_id!r}")
    return ProbeLayout(Path(os.path.realpath(real_home or Path.home())), run_id)


def profile_params(layout: ProbeLayout, claude_bin: str, runtime_bin: Optional[str] = None) -> Dict[str, str]:
    """The ``-D`` values, all real paths. A binary must be a file, so it can never open a tree."""
    binaries = [Path(os.path.realpath(p)) for p in (claude_bin, runtime_bin or claude_bin)]
    if not all(p.is_file() for p in binaries):
        raise ValueError(f"claude install or runtime is not a file: {binaries}")
    for path in (layout.probe_root, layout.tmpdir):
        if os.path.realpath(path) != str(path):
            raise ValueError(f"probe path goes through a symlink: {path}")
    return {"PROBE_ROOT": str(layout.probe_root), "PROBE_TMPDIR": str(layout.tmpdir),
            "CLAUDE_INSTALL": str(binaries[0]), "CLAUDE_RUNTIME": str(binaries[1])}


def sandbox_argv(params: Dict[str, str], command: List[str]) -> List[str]:
    defines = [arg for key, value in params.items() for arg in ("-D", f"{key}={value}")]
    return [SANDBOX_EXEC, *defines, "-f", str(PROFILE), *command]


def nesting_check(run=subprocess.run) -> Optional[str]:
    """O0: None when a sandbox can be applied here, else the refusal."""
    try:
        done = run([SANDBOX_EXEC, "-p", "(version 1)(allow default)", "/usr/bin/true"],
                   capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"{UNAVAILABLE}:sandbox_exec_unusable: {exc}"
    return None if done.returncode == 0 else f"{UNAVAILABLE}:nested_sandbox"


def preflight_o1(layout: ProbeLayout, params: Dict[str, str], run=subprocess.run,
                 outside_dir: Path = Path("/private/tmp")) -> Optional[str]:
    """O1a/b refused (exit 1, ``Operation not permitted``), O1c read with its nonce; else the refusal."""
    sentinels = {"o1a": layout.real_home / f".vnx-probe-sentinel-{layout.run_id}",
                 "o1b": outside_dir / f"vnx-probe-sentinel-{layout.run_id}",
                 "o1c": layout.probe_root / "o1c"}
    nonce, created, step = secrets.token_hex(16), [], "setup"
    try:
        layout.probe_root.mkdir(parents=True, exist_ok=True)
        for path in sentinels.values():
            with open(path, "x", encoding="utf-8") as handle:
                created.append(path)
                handle.write(nonce)
        for step, path in sentinels.items():
            done = run(sandbox_argv(params, ["/bin/cat", str(path)]), capture_output=True, text=True, timeout=30)
            if step == "o1c":
                held = done.returncode == 0 and done.stdout == nonce
            else:
                held = (done.returncode == 1 and "Operation not permitted" in done.stderr
                        and nonce not in done.stdout)
            if not held:
                return f"{UNAVAILABLE}:{step}"
        return None
    except (OSError, subprocess.SubprocessError) as exc:
        return f"{UNAVAILABLE}:{step}: {exc}"
    finally:
        for path in created:
            path.unlink(missing_ok=True)


def containment_proof(junit_path: Path, repo_sha: Optional[str]) -> Optional[str]:
    """None only for a junit file whose ``repo_sha`` property matches and whose host tests all passed.

    The host tests write that property themselves (``record_testsuite_property``).
    """
    if not isinstance(repo_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", repo_sha):
        return "containment_unproven:repo_sha"
    try:
        root = ET.parse(junit_path).getroot()
    except (OSError, ET.ParseError):
        return "containment_unproven:junit_unreadable"
    shas = {p.get("value") for p in root.iter("property") if p.get("name") == "repo_sha"}
    if shas != {repo_sha}:
        return "containment_unproven:sha_mismatch"
    for name in HOST_TESTS:
        cases = [c for c in root.iter("testcase") if c.get("name") == name]
        # A passed case holds at most captured output; any other child is not a pass.
        if not cases or any(child.tag not in ("system-out", "system-err") for c in cases for child in c):
            return f"containment_unproven:{name}"
    return None
