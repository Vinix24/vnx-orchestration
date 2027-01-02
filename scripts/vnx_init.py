#!/usr/bin/env python3
"""VNX Init — Python-led init/bootstrap orchestrator.

Unifies init, bootstrap-skills, bootstrap-terminals, bootstrap-hooks,
init-db, and intelligence-import under a single deterministic Python
entrypoint. Replaces the bash cmd_init() chain with structured output
and explicit error reporting.

Design:
  - Idempotent: safe to re-run at any time.
  - Each step reports PASS/SKIP/FAIL with actionable detail.
  - Path resolution uses vnx_paths.py (canonical Python resolver).
  - Shell sub-commands are called only where Python cannot replace them
    (e.g., regen-settings merge that sources bash libs).

Governance: G-R2 (receipts and runtime state even in simplified flows).
"""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR / "lib"))

from mcp_server_config import write_terminal_mcp_configs
import project_harnesses
from init_identity import claim_init_identity, holds_own_store
from project_id_derivation import PROJECT_FILE_NAME, derive_project_id
from project_id_migration import resolve_init_project_id, run_quality_intelligence_migration
from vnx_install import check_packages
from vnx_paths import ensure_env, resolve_paths
from vnx_skills import is_opted_out, iter_skill_dirs
from writable_copies import make_writable

# ---------------------------------------------------------------------------
# Result model
# ---------------------------------------------------------------------------

PASS = "pass"
SKIP = "skip"
FAIL = "fail"


@dataclass
class StepResult:
    name: str
    status: str  # pass | skip | fail
    message: str
    details: List[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Colors
# ---------------------------------------------------------------------------

GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
RESET = "\033[0m"
BOLD = "\033[1m"

STATUS_ICON = {
    PASS: f"{GREEN}OK{RESET}",
    SKIP: f"{YELLOW}SKIP{RESET}",
    FAIL: f"{RED}FAIL{RESET}",
}


def _log(step: StepResult) -> None:
    icon = STATUS_ICON.get(step.status, step.status)
    print(f"[init] [{icon}] {step.name}: {step.message}")
    for d in step.details:
        print(f"       {d}")


# ---------------------------------------------------------------------------
# Step: runtime layout
# ---------------------------------------------------------------------------

def ensure_runtime_layout(paths: Dict[str, str]) -> StepResult:
    """Create the runtime data tree under the resolved VNX_DATA_DIR.

    PR-PIP-2: VNX_DATA_DIR is resolved by vnx_paths (explicit override >
    VNX_DATA_HOME > existing ~/.vnx-data/<id> > existing project-local
    .vnx-data > central default ~/.vnx-data/<id>), so a fresh install lands
    outside the project map while existing dev checkouts keep their
    project-local tree.
    """
    data_dir = Path(paths["VNX_DATA_DIR"])
    dispatch_dir = Path(paths["VNX_DISPATCH_DIR"])

    dirs = [
        data_dir,
        Path(paths["VNX_STATE_DIR"]),
        Path(paths["VNX_LOGS_DIR"]),
        Path(paths["VNX_PIDS_DIR"]),
        Path(paths["VNX_LOCKS_DIR"]),
        dispatch_dir / "pending",
        dispatch_dir / "active",
        dispatch_dir / "completed",
        dispatch_dir / "rejected",
        dispatch_dir / "failed",
        Path(paths["VNX_REPORTS_DIR"]),
        Path(paths["VNX_DB_DIR"]),
        data_dir / "receipts",
        data_dir / "profiles",
        data_dir / "startup_presets",
    ]

    created = []
    for d in dirs:
        if not d.exists():
            d.mkdir(parents=True, exist_ok=True)
            created.append(str(d))

    if created:
        return StepResult("runtime-layout", PASS, f"Created {len(created)} directories",
                          [f"  + {c}" for c in created[:5]])
    return StepResult("runtime-layout", SKIP, "All directories already exist")


# ---------------------------------------------------------------------------
# Step: write profiles
# ---------------------------------------------------------------------------

PROFILES = {
    "claude-only.env": (
        "# VNX Profile: claude-only\n"
        "# All worker terminals use Claude Code (claude).\n"
        "VNX_T1_PROVIDER=claude_code\n"
        "VNX_T2_PROVIDER=claude_code\n"
    ),
    "claude-codex.env": (
        "# VNX Profile: claude-codex\n"
        "# T1 uses Codex CLI, T2 uses Claude Code.\n"
        "VNX_T1_PROVIDER=codex_cli\n"
        "VNX_T2_PROVIDER=claude_code\n"
    ),
    "claude-gemini.env": (
        "# VNX Profile: claude-gemini\n"
        "# T1 uses Gemini CLI, T2 uses Claude Code.\n"
        "VNX_T1_PROVIDER=gemini_cli\n"
        "VNX_T2_PROVIDER=claude_code\n"
    ),
    "full-multi.env": (
        "# VNX Profile: full-multi\n"
        "# T1 uses Codex CLI, T2 uses Gemini CLI.\n"
        "VNX_T1_PROVIDER=codex_cli\n"
        "VNX_T2_PROVIDER=gemini_cli\n"
    ),
}


def write_profiles(paths: Dict[str, str]) -> StepResult:
    """Write default provider profiles if missing."""
    profiles_dir = Path(paths["VNX_DATA_DIR"]) / "profiles"
    profiles_dir.mkdir(parents=True, exist_ok=True)

    written = []
    for name, content in PROFILES.items():
        target = profiles_dir / name
        if not target.exists():
            target.write_text(content)
            written.append(name)

    if written:
        return StepResult("profiles", PASS, f"Wrote {len(written)} provider profiles")
    return StepResult("profiles", SKIP, "All profiles already exist")


# ---------------------------------------------------------------------------
# Step: config
# ---------------------------------------------------------------------------

def write_config(paths: Dict[str, str]) -> StepResult:
    """Write .vnx/config.yml if missing."""
    config_dir = Path(paths["PROJECT_ROOT"]) / ".vnx"
    config_file = config_dir / "config.yml"

    if config_file.exists():
        return StepResult("config", SKIP, f"Keeping existing: {config_file}")

    config_dir.mkdir(parents=True, exist_ok=True)
    vnx_home = paths["VNX_HOME"]
    templates_dir = str(Path(vnx_home) / "templates" / "terminals")

    config_file.write_text(
        f'# Generated by vnx init\n'
        f'project_root: "{paths["PROJECT_ROOT"]}"\n'
        f'vnx_home: "{vnx_home}"\n'
        f'vnx_data_dir: "{paths["VNX_DATA_DIR"]}"\n'
        f'terminals_template_dir: "{templates_dir}"\n'
    )
    return StepResult("config", PASS, f"Wrote: {config_file}")


# ---------------------------------------------------------------------------
# Step: bootstrap skills
# ---------------------------------------------------------------------------

def _refresh_canon_skills(canon_dirs: List[Path], target: Path) -> "tuple[int, int]":
    """Refresh each canon skill into target/<name>/ in place.

    ``target`` (.claude/skills and its codex/gemini mirrors) is a MIXED dir:
    shipped canon skills co-exist with project-authored skills (ADR
    2026-07-14 skills-in-consumers-ssot §11). Only directory names present in
    ``canon_dirs`` are touched; anything else under target is project-authored
    and is left byte-for-byte untouched. A target skill dir carrying the
    ``.vnx-skip-sync`` marker is preserved even when its name matches canon,
    so a consumer can pin a local customization of a canon skill.

    Returns (canon_refreshed_count, project_preserved_count).
    """
    if target.is_symlink():
        target.unlink()

    target.mkdir(parents=True, exist_ok=True)
    use_rsync = shutil.which("rsync") is not None

    canon_names = {skill_dir.name for skill_dir in canon_dirs}
    refreshed = 0
    for skill_dir in canon_dirs:
        dest = target / skill_dir.name
        if dest.exists() and is_opted_out(dest):
            continue
        if use_rsync:
            subprocess.run(["rsync", "-a", f"{skill_dir}/", f"{dest}/"],
                           check=True, capture_output=True)
        else:
            if dest.exists():
                make_writable(dest, dest)  # the whole copy goes, stale folders included
                shutil.rmtree(dest)
            shutil.copytree(str(skill_dir), str(dest))
        make_writable(skill_dir, dest)
        refreshed += 1

    preserved = sum(
        1 for child in target.iterdir()
        if child.is_dir() and child.name not in canon_names
    )

    return refreshed, preserved


# Top-level (non-directory) files in the shipped skills root that are shipped
# canon config, not project-authored, and must ship alongside the per-skill
# dirs. `skills.yaml` is the registry `vnx doctor` and skill validation read
# from the target root, not from a per-skill subdirectory (OI-624).
SKILLS_REGISTRY_FILES = ("skills.yaml",)


class RegistryCopyError(RuntimeError):
    """Raised when a shipped registry file cannot be safely synced to target."""


def _refresh_registry_files(shipped: Path, target: Path) -> "tuple[int, int]":
    """Seed shipped top-level registry file(s) into target, copy-if-missing only.

    Unlike the per-skill dirs (`_refresh_canon_skills`, never-drift-from-canon),
    `skills.yaml` is a MIXED file by its own contract: consumers extend it with
    project-specific skill registrations (ADR-032). Clobbering it on every run
    would destroy those extensions, so a registry file already present at the
    target is left byte-for-byte untouched — only a MISSING target file is
    seeded from canon.

    Must be called with a `target` directory that already exists (the normal
    call order runs `_refresh_canon_skills(canon_dirs, target)` first, which
    both removes a stale target-level symlink and creates the directory).

    Raises RegistryCopyError (fail-loud, never silently skipped) when:
      - the shipped source file is missing.
      - the target path is itself a symlink (refuses to follow it, since that
        could write outside the project root).
      - the target directory resolves outside itself between mkdir and write
        (defense-in-depth against a swapped-out parent dir).

    Returns (copied_count, preserved_count).
    """
    copied = 0
    preserved = 0
    for name in SKILLS_REGISTRY_FILES:
        src = shipped / name
        if not src.is_file():
            raise RegistryCopyError(f"Missing shipped registry file: {src}")

        dest = target / name
        if dest.is_symlink():
            raise RegistryCopyError(
                f"Refusing to write registry file through symlink: {dest} "
                f"-> {os.path.realpath(str(dest))}"
            )
        # OI-660: only a REAL, non-empty file counts as an existing registry to
        # preserve. A zero-byte file (or a directory named skills.yaml) is the
        # exact "corrupt/absent" case that must be re-seeded from canon, not
        # left to survive bootstrap byte-for-byte as 'preserved'.
        if dest.is_file() and dest.stat().st_size > 0:
            preserved += 1
            continue

        resolved_target = os.path.realpath(str(target))
        resolved_dest_dir = os.path.realpath(str(dest.parent))
        if resolved_dest_dir != resolved_target:
            raise RegistryCopyError(
                f"Refusing registry write: {dest} resolves outside target dir {target}"
            )

        fd, tmp_path = tempfile.mkstemp(prefix=f".{name}.", suffix=".tmp", dir=str(target))
        try:
            with os.fdopen(fd, "wb") as tmp_f, open(src, "rb") as src_f:
                shutil.copyfileobj(src_f, tmp_f)
            shutil.copystat(str(src), tmp_path)
            make_writable(src, Path(tmp_path))
            os.replace(tmp_path, str(dest))
        except OSError as e:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            raise RegistryCopyError(f"Failed to copy registry file {src} -> {dest}: {e}") from e
        copied += 1

    return copied, preserved


def bootstrap_skills(paths: Dict[str, str]) -> StepResult:
    """Refresh shipped canon skills into .claude/skills/ (and multi-provider dirs).

    Per-skill refresh, not dir-level copy-once: each shipped skill under
    VNX_HOME/skills is re-synced into the target by name every run, so a
    consumer's canon skills can never freeze/drift from fabric canon. Skill
    dirs whose name isn't in the shipped set are project-authored and are
    never touched.

    The top-level `skills.yaml` registry is different: it is a MIXED file
    (canon entries + a consumer's own project-specific registrations, per
    ADR-032), so it is seeded copy-if-missing rather than refreshed every
    run — see `_refresh_registry_files`.
    """
    project_root = Path(paths["PROJECT_ROOT"])
    vnx_home = Path(paths["VNX_HOME"])
    shipped = vnx_home / "skills"
    target = project_root / ".claude" / "skills"

    if not shipped.is_dir():
        return StepResult("skills", FAIL, f"Missing shipped skills: {shipped}")

    canon_dirs = list(iter_skill_dirs(shipped))
    if not canon_dirs:
        return StepResult("skills", FAIL, f"No canon skill directories found under: {shipped}")

    # Before the copy: repairs an earlier read-only copy, also in a mirror that is not declared.
    for copy_dir in (".claude", ".agents", ".gemini"):
        make_writable(shipped, project_root / copy_dir / "skills")

    refreshed, preserved = _refresh_canon_skills(canon_dirs, target)
    try:
        reg_copied, reg_preserved = _refresh_registry_files(shipped, target)
    except RegistryCopyError as e:
        return StepResult("skills", FAIL, f"Registry sync failed for {target}: {e}")

    details = [
        f".claude/skills: refreshed {refreshed} canon skill(s), "
        f"preserved {preserved} project skill(s), "
        f"{reg_copied} registry file(s) seeded, {reg_preserved} preserved (already present)"
    ]

    return _sync_declared_mirrors(paths, project_root, shipped, canon_dirs, target, refreshed, details)


def _sync_declared_mirrors(paths, project_root, shipped, canon_dirs, target, refreshed, details) -> StepResult:
    """The mirror of each declared harness (ADR-125), then the result of the whole skills step."""
    try:
        names = project_harnesses.declared_in(project_root, paths["VNX_STATE_DIR"])
    except project_harnesses.HarnessesUnreadable as e:
        return StepResult("skills", FAIL, f"No codex or gemini skill mirror written: {e}", details)
    for cli, skill_dir in [
        ("codex", project_root / ".agents" / "skills"),
        ("gemini", project_root / ".gemini" / "skills"),
    ]:
        if cli in names:
            r, p = _refresh_canon_skills(canon_dirs, skill_dir)
            try:
                reg_c, reg_p = _refresh_registry_files(shipped, skill_dir)
            except RegistryCopyError as e:
                return StepResult("skills", FAIL, f"Registry sync failed for {skill_dir}: {e}")
            details.append(
                f"Synced to {cli} ({skill_dir}): refreshed {r} canon skill(s), "
                f"preserved {p} project skill(s), "
                f"{reg_c} registry file(s) seeded, {reg_p} preserved (already present)"
            )
        elif skill_dir.exists():
            details.append(f"Left {skill_dir} as it is: {cli} is not declared. To declare it: vnx config set "
                           f'{project_harnesses.KEY} {",".join((*names, cli))} --reason "<why>"')

    return StepResult("skills", PASS,
                      f"Refreshed {refreshed} canon skill(s) in {target}", details)


# ---------------------------------------------------------------------------
# Step: bootstrap terminals
# ---------------------------------------------------------------------------

def bootstrap_terminals(paths: Dict[str, str], force: bool = False,
                        terminal_ids: Optional[List[str]] = None) -> StepResult:
    """Create .claude/terminals/{T0..T3}/ with CLAUDE.md and .mcp.json."""
    project_root = Path(paths["PROJECT_ROOT"])
    vnx_home = Path(paths["VNX_HOME"])
    templates_dir = vnx_home / "templates" / "terminals"
    terminals_dir = project_root / ".claude" / "terminals"
    terminals_dir.mkdir(parents=True, exist_ok=True)

    if terminal_ids is None:
        terminal_ids = ["T0", "T1", "T2", "T3"]

    written = []
    skipped = []

    for tid in terminal_ids:
        target_dir = terminals_dir / tid
        target_file = target_dir / "CLAUDE.md"
        template_file = templates_dir / f"{tid}.md"

        target_dir.mkdir(parents=True, exist_ok=True)

        if not template_file.exists():
            return StepResult("terminals", FAIL, f"Missing template: {template_file}")

        make_writable(template_file, target_file)
        if target_file.exists() and not force:
            skipped.append(tid)
            continue

        shutil.copy2(str(template_file), str(target_file))
        make_writable(template_file, target_file)
        written.append(tid)

    # Generate .mcp.json per terminal (global MCP servers masked by name)
    _generate_mcp_configs(terminals_dir, terminal_ids, force)

    # Pre-trust for Gemini CLI
    _pretrust_gemini(project_root)

    details = []
    if written:
        details.append(f"Wrote CLAUDE.md: {', '.join(written)}")
    if skipped:
        details.append(f"Kept existing: {', '.join(skipped)}")

    if written:
        return StepResult("terminals", PASS, f"Bootstrapped {len(written)} terminals", details)
    return StepResult("terminals", SKIP, "All terminals already exist", details)


def _generate_mcp_configs(terminals_dir: Path, terminal_ids: List[str], force: bool) -> None:
    """Write .mcp.json per terminal: every global MCP server masked by name only.

    The implementation is shared with `vnx bootstrap-terminals` and lives in
    scripts/lib/mcp_server_config.py, together with what Claude Code was measured to do
    with such a file. No definition, env or header is copied out of the global config.
    """
    write_terminal_mcp_configs(terminals_dir, terminal_ids, force)


def _pretrust_gemini(project_root: Path) -> None:
    """Pre-populate Gemini trust file to avoid first-launch crash."""
    if not shutil.which("gemini"):
        return

    trust_file = Path.home() / ".gemini" / "trustedFolders.json"
    trust_file.parent.mkdir(parents=True, exist_ok=True)

    trust: Dict = {}
    if trust_file.exists():
        try:
            with open(trust_file) as f:
                trust = json.load(f)
        except (json.JSONDecodeError, OSError):
            pass

    entries = {
        str(project_root): "TRUST_FOLDER",
        str(project_root / ".claude" / "terminals"): "TRUST_FOLDER",
    }

    changed = False
    for path, level in entries.items():
        if path not in trust:
            trust[path] = level
            changed = True

    if changed:
        with open(trust_file, "w") as f:
            json.dump(trust, f, indent=2)
            f.write("\n")


# ---------------------------------------------------------------------------
# Step: bootstrap hooks
# ---------------------------------------------------------------------------

REGEN_TIMEOUT_SECONDS = 15
PATCH_TIMEOUT_SECONDS = 15
# A first migration took 0.6s; the rest is room for a loaded machine.
MIGRATE_TIMEOUT_SECONDS = 120
# A dead pin names two paths and the repair at the end; 200 characters cut the repair off.
STDERR_LINE_LIMIT = 1000

def _is_package(vnx_home: Path) -> bool:
    """An engine from the wheel: it holds the scripts, and no `bin/vnx` to start them with."""
    return not os.path.lexists(vnx_home / "bin" / "vnx") and (vnx_home / "scripts" / "vnx_settings_merge.py").is_file()


def _package_pin_refusal(paths: Dict[str, str]) -> Optional[str]:
    """Why the package may not render for this project, or None. It is one version, so it answers only that pin."""
    import pinned_engine
    root, reexec = Path(paths["PROJECT_ROOT"]).resolve(), pinned_engine._reexec
    with pinned_engine._quiet_pin_reader():  # its warning says that the run goes on, and here it does not
        pin_dir, (pin, _) = reexec._find_pin_dir(root), reexec._read_pin(root)
    running, wanted = reexec._running_version(Path(paths["VNX_HOME"])), reexec._normalize_version(pin or "")
    if pin_dir is None or (pin and running and reexec._normalize_version(running) == wanted):
        return None
    what = f"this project pins VNX {pin}" if pin else "no version can be read"
    way = f"run `pip install vnx-orchestration=={wanted}`, or use an installed version {wanted}" if pin else "write a version in it"
    return f"{what} ({pin_dir / reexec.PIN_FILE_NAME}) and the installed package is {running or 'unknown'}; {way}"


def bootstrap_hooks(paths: Dict[str, str]) -> StepResult:
    """Deploy SessionStart hook and trigger settings merge."""
    project_root = Path(paths["PROJECT_ROOT"])
    vnx_home = Path(paths["VNX_HOME"])
    shipped_hook = vnx_home / "hooks" / "sessionstart.sh"

    if not shipped_hook.exists():
        return StepResult("hooks", FAIL, f"Missing shipped hook: {shipped_hook}")
    package = _is_package(vnx_home)
    if package and (refusal := _package_pin_refusal(paths)):  # before the first write
        return StepResult("hooks", FAIL, _with_repair(refusal, "vnx setup"))

    hooks_dir = project_root / ".claude" / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)

    target_hook = hooks_dir / "sessionstart.sh"
    make_writable(shipped_hook, target_hook)
    shutil.copy2(str(shipped_hook), str(target_hook))
    os.chmod(str(target_hook), 0o755)

    merge_failure = _merge_settings(paths)  # writes what it can without the packages
    failure = merge_failure if package else _missing_required(vnx_home) or merge_failure  # the package runs its own Python
    if failure:
        return StepResult("hooks", FAIL, _with_repair(failure, "vnx setup" if package else "vnx regen-settings --merge"))
    return StepResult("hooks", PASS, f"Deployed: {target_hook}")


def _missing_required(vnx_home: Path) -> Optional[str]:
    """Name the required packages the merge cannot run without, or None.

    Judged apart from the merge: regen-settings exits 0 without them (OI-3643).
    """
    missing = [c.message for c in check_packages(vnx_home) if c.status == "fail"]
    return ("\n" if any("\n" in m for m in missing) else "; ").join(missing) or None


def _with_repair(failure: str, command: str) -> str:
    """Append the repair command without gluing it onto a command line in `failure`."""
    separator = "\n" if "\n" in failure else "; "
    return f"{failure}{separator}repair with: {command}"


def _run_vnx(paths: Dict[str, str], argv: List[str], timeout: float,
             extra_env: Optional[Dict[str, str]] = None, program: str = "") -> Tuple[Optional[str], str]:
    """Run `vnx <argv>`; return (why it failed or None, last line of stderr)."""
    name = Path(argv[0]).name
    try:
        proc = subprocess.run(
            [program or str(Path(paths["VNX_HOME"]) / "bin" / "vnx"), *argv],
            capture_output=True, text=True, errors="replace", timeout=timeout,
            env={**os.environ, "PROJECT_ROOT": paths["PROJECT_ROOT"],
                 "VNX_HOME": paths["VNX_HOME"], **(extra_env or {})},
        )
    except subprocess.TimeoutExpired:
        return f"{name} timed out after {timeout}s", ""
    except OSError as exc:
        return f"{name} could not start: {exc}"[:200], ""
    lines = proc.stderr.strip().splitlines()
    last = lines[-1].strip()[:STDERR_LINE_LIMIT] if lines else "no stderr output"
    if proc.returncode != 0:
        return f"{name} exit {proc.returncode}: {last}", last
    return None, last


def _merge_settings(paths: Dict[str, str]) -> Optional[str]:
    """Run the settings merge (bash libs); return why it failed, or None."""
    runs, program = [["regen-settings", "--merge", "--no-backup"]], ""
    if _is_package(Path(paths["VNX_HOME"])):  # the two scripts that scripts/commands/regen_settings.sh runs, with its arguments
        args = ["--merge", "--project-root", paths["PROJECT_ROOT"], "--vnx-home", paths["VNX_HOME"], "--no-backup"]
        runs, program = [[f"{paths['VNX_HOME']}/scripts/vnx_{name}_merge.py", *args]
                         for name in ("settings", "worker_permissions")], sys.executable
    for argv in runs:  # with `program` in the place of `bin/vnx`
        failure, last = _run_vnx(paths, argv, REGEN_TIMEOUT_SECONDS, program=program)
        if failure:
            return failure
    if not (Path(paths["PROJECT_ROOT"]) / ".claude" / "settings.json").is_file():
        return f"regen-settings wrote no .claude/settings.json: {last}"
    return None


# ---------------------------------------------------------------------------
# Step: init-db
# ---------------------------------------------------------------------------

def _read_init_marker(root: Path) -> Optional[str]:
    """Missing markers allow derivation; invalid/unreadable markers refuse init."""
    marker = root / PROJECT_FILE_NAME
    if marker.is_symlink():
        raise ValueError(f"Refusing symlink project marker: {marker}")
    if not marker.exists():
        return None
    return derive_project_id(root, explicit=marker.read_text(encoding="utf-8").split("\n", 1)[0].strip())


def anchor_init_project_id(paths: Dict[str, str]) -> str:
    """Validate all init identities under one lock before publishing the marker."""
    data = Path(paths["VNX_DATA_DIR"])
    data.mkdir(parents=True, exist_ok=True)
    marker = data / PROJECT_FILE_NAME
    # Check and publish under one persistent lock; concurrent init cannot overwrite.
    with (data / f"{PROJECT_FILE_NAME}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        existing = _read_init_marker(data)
        project_marker = _read_init_marker(Path(paths["PROJECT_ROOT"]))
        explicit = paths.get("VNX_PROJECT_ID", os.environ.get("VNX_PROJECT_ID"))
        pid = derive_project_id(paths["PROJECT_ROOT"], explicit=explicit,
                                marker=existing or project_marker)
        for source, value in (("data marker", existing), ("project marker", project_marker)):
            if value is not None and value != pid:
                raise ValueError(f"project_id conflict: {source}={value!r}, init={pid!r}")
        pid = resolve_init_project_id(
            Path(paths["VNX_STATE_DIR"]) / "quality_intelligence.db",
            candidate_project_id=pid,
        )
        if existing is None:
            temporary = marker.with_name(marker.name + ".tmp")
            with temporary.open("x", encoding="utf-8") as output:
                output.write(pid + "\n")
            os.replace(temporary, marker)
        paths["VNX_PROJECT_ID"] = pid
        return pid


def init_db(paths: Dict[str, str]) -> StepResult:
    """Initialize and stamp the quality store with the anchored project identity."""
    vnx_home = Path(paths["VNX_HOME"])
    state_dir = Path(paths["VNX_STATE_DIR"])
    schema_file = vnx_home / "schemas" / "quality_intelligence.sql"
    db_path = state_dir / "quality_intelligence.db"
    db_init_script = vnx_home / "scripts" / "quality_db_init.py"

    if not schema_file.exists():
        return StepResult("init-db", SKIP, "Schema file not found (skipping)")

    try:
        project_id = anchor_init_project_id(paths)
        state_dir.mkdir(parents=True, exist_ok=True)
        if db_init_script.exists():
            subprocess.run(
                [sys.executable, str(db_init_script)],
                capture_output=True, timeout=30, check=True,
                env={**os.environ, **paths},
            )
        else:
            # Legacy source layouts still apply their schema with the same identity.
            with sqlite3.connect(str(db_path)) as conn:
                conn.executescript(schema_file.read_text())
        run_quality_intelligence_migration(db_path, default_project_id=project_id)
        return StepResult("init-db", PASS, "Quality intelligence database ready")
    except subprocess.CalledProcessError as e:
        return StepResult("init-db", FAIL,
                          f"quality_db_init.py failed: {(e.stderr + e.stdout).decode()[:500]}")
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as e:
        return StepResult("init-db", FAIL, str(e))


# ---------------------------------------------------------------------------
# Step: runtime-db
# ---------------------------------------------------------------------------

def _dispatches_fault(db_path: Path) -> Optional[str]:
    """Why this store cannot take a dispatch, or None. Reads only."""
    try:
        conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(dispatches)")}
        finally:
            conn.close()
    except (OSError, sqlite3.Error) as exc:
        return f"cannot read {db_path}: {exc}"
    return None if "project_id" in columns else f"{db_path}: dispatches has no project_id"


def _runtime_db_result(db_path: Path, status: str, message: str) -> StepResult:
    """`status` when the store can take a dispatch, otherwise FAIL with the repair."""
    fault = _dispatches_fault(db_path)
    if fault:
        return StepResult("runtime-db", FAIL, _with_repair(fault, "vnx migrate"))
    return StepResult("runtime-db", status, message)


def init_runtime_db(paths: Dict[str, str]) -> StepResult:
    """Make runtime_coordination.db through `vnx migrate`; never touch an existing one."""
    db_path = Path(paths["VNX_STATE_DIR"]) / "runtime_coordination.db"
    try:
        db_path.lstat()
    except FileNotFoundError:
        pass
    except OSError as exc:
        return StepResult("runtime-db", FAIL,
                          _with_repair(f"cannot inspect {db_path}: {exc}", "vnx migrate"))
    else:
        return _runtime_db_result(db_path, SKIP, "Runtime database already present")

    if not (Path(paths["VNX_HOME"]) / "bin" / "vnx").exists():
        return StepResult("runtime-db", SKIP, "vnx binary not found")

    # The child must use this init's store and identity, not resolve its own.
    store = {"VNX_DATA_DIR": paths["VNX_DATA_DIR"], "VNX_DATA_DIR_EXPLICIT": "1"}
    if paths.get("VNX_PROJECT_ID"):
        store["VNX_PROJECT_ID"] = paths["VNX_PROJECT_ID"]
    failure, _ = _run_vnx(paths, ["migrate", "--project-dir", paths["PROJECT_ROOT"]],
                          MIGRATE_TIMEOUT_SECONDS, store)
    if failure:
        return StepResult("runtime-db", FAIL, _with_repair(failure, "vnx migrate"))
    return _runtime_db_result(db_path, PASS, "Runtime database ready")


# ---------------------------------------------------------------------------
# Step: generate tri-files (AGENTS.md + GEMINI.md mirror of CLAUDE.md)
# ---------------------------------------------------------------------------

_BOOTSTRAP_START = "<!-- VNX:BEGIN BOOTSTRAP -->"
_BOOTSTRAP_END = "<!-- VNX:END BOOTSTRAP -->"


def generate_tri_files(paths: Dict[str, str]) -> StepResult:
    """Generate AGENTS.md + GEMINI.md mirroring CLAUDE.md bootstrap block.

    Extracts the VNX bootstrap block from CLAUDE.md and writes/updates
    AGENTS.md and GEMINI.md so all three provider instruction files stay
    in sync. Idempotent: skips files whose bootstrap block is already current.
    """
    project_root = Path(paths["PROJECT_ROOT"])
    claude_md = project_root / "CLAUDE.md"

    if not claude_md.exists():
        return StepResult("tri-files", SKIP, "CLAUDE.md not found; skipping tri-file generation")

    try:
        content = claude_md.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return StepResult("tri-files", FAIL, f"Cannot read CLAUDE.md: {exc}")
    start_idx = content.find(_BOOTSTRAP_START)
    end_idx = content.find(_BOOTSTRAP_END)
    if start_idx == -1 or end_idx == -1:
        return StepResult("tri-files", SKIP, "No VNX bootstrap block in CLAUDE.md; skipping")

    bootstrap_block = content[start_idx:end_idx + len(_BOOTSTRAP_END)]

    generated = []
    for filename in ("AGENTS.md", "GEMINI.md"):
        target = project_root / filename
        if target.exists():
            existing = target.read_text(encoding="utf-8")
            if bootstrap_block in existing:
                continue
            s = existing.find(_BOOTSTRAP_START)
            e = existing.find(_BOOTSTRAP_END)
            if s != -1 and e != -1:
                updated = existing[:s] + bootstrap_block + existing[e + len(_BOOTSTRAP_END):]
            else:
                updated = bootstrap_block + "\n"
        else:
            updated = bootstrap_block + "\n"

        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_text(updated, encoding="utf-8")
        os.replace(tmp, target)
        generated.append(filename)

    if generated:
        return StepResult("tri-files", PASS, f"Generated/updated: {', '.join(generated)}")
    return StepResult("tri-files", SKIP, "AGENTS.md + GEMINI.md already in sync with CLAUDE.md")


# ---------------------------------------------------------------------------
# Step: patch agent files
# ---------------------------------------------------------------------------

def patch_agent_files(paths: Dict[str, str]) -> StepResult:
    """Insert/update VNX marked block in CLAUDE.md / AGENTS.md."""
    vnx_bin = Path(paths["VNX_HOME"]) / "bin" / "vnx"
    if not vnx_bin.exists():
        return StepResult("agent-files", SKIP, "vnx binary not found")

    failure, _ = _run_vnx(paths, ["patch-agent-files"], PATCH_TIMEOUT_SECONDS)
    if failure:
        return StepResult("agent-files", FAIL, _with_repair(failure, "vnx patch-agent-files"))
    return StepResult("agent-files", PASS, "Agent files patched")


# ---------------------------------------------------------------------------
# Step: intelligence import
# ---------------------------------------------------------------------------

def intelligence_import(paths: Dict[str, str]) -> StepResult:
    """Import git-tracked intelligence into SQLite."""
    intel_dir = Path(paths.get("VNX_INTELLIGENCE_DIR",
                               Path(paths.get("VNX_CANONICAL_ROOT") or paths["VNX_HOME"]) / ".vnx-intelligence"))
    export_dir = intel_dir / "db_export"

    if not export_dir.is_dir():
        return StepResult("intelligence-import", SKIP, "No .vnx-intelligence/db_export found")

    import_script = Path(paths["VNX_HOME"]) / "scripts" / "intelligence_import.py"
    if not import_script.exists():
        return StepResult("intelligence-import", SKIP, "Import script not found")

    try:
        subprocess.run(
            [sys.executable, str(import_script)],
            capture_output=True, timeout=60, check=True,
            env={**os.environ, **{k: v for k, v in paths.items()}},
        )
        return StepResult("intelligence-import", PASS, "Intelligence imported into SQLite")
    except subprocess.CalledProcessError as e:
        return StepResult("intelligence-import", FAIL,
                          f"Import failed: {e.stderr.decode()[:200]}")


# ---------------------------------------------------------------------------
# Main orchestrator
# ---------------------------------------------------------------------------

def run_init(paths: Dict[str, str], skip_hooks: bool = False,
             starter: bool = False) -> List[StepResult]:
    """Execute the full init sequence, returning structured results."""
    results: List[StepResult] = []

    results.append(ensure_runtime_layout(paths))

    if starter:
        results.append(StepResult("profiles", SKIP,
                                  "Starter mode: single provider, profiles not needed"))
    else:
        results.append(write_profiles(paths))

    results.append(write_config(paths))
    results.append(bootstrap_skills(paths))

    if starter:
        # Starter mode: only bootstrap T0
        results.append(bootstrap_terminals(paths, terminal_ids=["T0"]))
    else:
        results.append(bootstrap_terminals(paths))

    if not skip_hooks:
        results.append(bootstrap_hooks(paths))

    results.append(generate_tri_files(paths))
    results.append(patch_agent_files(paths))
    results.append(init_db(paths))
    if results[-1].status == FAIL:
        return results
    results.append(init_runtime_db(paths))
    if results[-1].status == FAIL:
        return results
    results.append(intelligence_import(paths))

    return results


# bin/vnx exports these from its own guess of the store, made before the marker existed.
_STORE_ENV_KEYS = tuple(f"VNX_{name}_DIR" for name in (
    "DATA", "STATE", "DISPATCH", "LOGS", "PIDS", "LOCKS", "SOCKETS", "REPORTS",
    "HEADLESS_REPORTS", "DB",
))


def claim_new_project_identity() -> None:
    """Give a new project its root marker and central store before any path is resolved.

    Left alone: an explicit data dir, a root marker, or a .vnx-data that holds a store.
    The id and its record come from init_identity, which the pip entry calls too.
    Raises ValueError for an invalid id or a folder name that is already a store.
    """
    root = Path(resolve_paths()["PROJECT_ROOT"])
    marker = root / PROJECT_FILE_NAME
    if (os.environ.get("VNX_DATA_DIR_EXPLICIT") == "1" or marker.exists()
            or marker.is_symlink() or holds_own_store(root)):
        return
    sys.path.insert(0, str(SCRIPT_DIR.parent))
    from vnx_cli.commands.init_cmd import _write_project_id_marker

    claim_init_identity(root, os.environ.get("VNX_PROJECT_ID") or None,
                        claim_store=True, write_marker=_write_project_id_marker)
    # bin/vnx guessed a store before the marker existed; for a nested repository that
    # guess is the outer project's store.
    guesses = [root / ".vnx-data"]
    if os.environ.get("VNX_DATA_DIR"):
        guesses.append(Path(os.environ["VNX_DATA_DIR"]))
    guesses = [guess.resolve() for guess in guesses]
    for key, value in list(os.environ.items()):
        if key in _STORE_ENV_KEYS and value and any(Path(value).resolve().is_relative_to(guess) for guess in guesses):
            del os.environ[key]


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="VNX Init — unified bootstrap orchestrator")
    parser.add_argument("--skip-hooks", action="store_true",
                        help="Skip hooks deployment (useful in CI)")
    parser.add_argument("--json", action="store_true",
                        help="Output results as JSON")
    parser.add_argument("--starter", action="store_true",
                        help="Initialize in starter mode (single terminal, no tmux)")
    parser.add_argument("--operator", action="store_true",
                        help="Initialize in operator mode (full tmux grid)")
    parser.add_argument("--step", choices=[
        "layout", "profiles", "config", "skills", "terminals",
        "hooks", "tri-files", "agent-files", "init-db", "intelligence-import",
    ], help="Run only a specific step")
    args = parser.parse_args()

    if not args.step:
        try:
            claim_new_project_identity()
        except (OSError, ValueError) as exc:
            print(f"[init] [{STATUS_ICON[FAIL]}] identity: {exc}", file=sys.stderr)
            return 1
    paths = ensure_env()

    if args.step:
        step_map = {
            "layout": lambda: ensure_runtime_layout(paths),
            "profiles": lambda: write_profiles(paths),
            "config": lambda: write_config(paths),
            "skills": lambda: bootstrap_skills(paths),
            "terminals": lambda: bootstrap_terminals(paths),
            "hooks": lambda: bootstrap_hooks(paths),
            "tri-files": lambda: generate_tri_files(paths),
            "agent-files": lambda: patch_agent_files(paths),
            "init-db": lambda: init_db(paths),
            "intelligence-import": lambda: intelligence_import(paths),
        }
        results = [step_map[args.step]()]
    else:
        results = run_init(paths, skip_hooks=args.skip_hooks,
                           starter=args.starter)

    if args.json:
        out = [{"name": r.name, "status": r.status, "message": r.message,
                "details": r.details} for r in results]
        print(json.dumps(out, indent=2))
    else:
        for r in results:
            _log(r)

        failures = [r for r in results if r.status == FAIL]
        if failures:
            print(f"\n{RED}[init] {len(failures)} step(s) failed.{RESET}")
        else:
            print(f"\n{GREEN}[init] Done. Runtime root: {paths['VNX_DATA_DIR']}{RESET}")
            print(f"[init] Next: vnx doctor")
        if not args.step:
            sys.path.insert(0, str(SCRIPT_DIR.parent))  # the tree's own vnx_cli
            from vnx_cli.commands.init_cmd import _print_store_split

            _print_store_split(Path(paths["PROJECT_ROOT"]))

    return 1 if any(r.status == FAIL for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
