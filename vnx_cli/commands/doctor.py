#!/usr/bin/env python3
"""vnx doctor — validate prerequisites and project structure."""

import contextlib
import json
import logging
import os
import plistlib
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from pathlib import Path
from typing import NamedTuple
from xml.parsers.expat import ExpatError

from vnx_cli import _engine, git_readiness
from vnx_cli._reexec import PIN_FILE_NAME, _find_pin_dir, _normalize_version, _resolve_pinned_dir

logger = logging.getLogger(__name__)

PASS = "PASS"
WARN = "WARN"
FAIL = "FAIL"

# Minimum runtime_schema_version for runtime_coordination.db
MIN_RUNTIME_SCHEMA_VERSION = 10


class Check(NamedTuple):
    name: str
    status: str
    detail: str
    stage: str = ""  # a WARN that a stage reads as more: "holds" it back, or "unmeasured" (scripts/lib/readiness.py)


def _check_tools() -> list[Check]:
    results = []
    for tool in ("python3", "git"):
        found = shutil.which(tool)
        results.append(Check(
            name=f"tool:{tool}",
            status=PASS if found else FAIL,
            detail=found or f"{tool} not found in PATH",
        ))
    # Audit F9: jq is used only by the bash operator surface; the pip CLI is pure Python, so a
    # missing jq must not hard-FAIL `vnx doctor`. WARN instead.
    jq = shutil.which("jq")
    results.append(Check(
        name="tool:jq",
        status=PASS if jq else WARN,
        detail=jq or "jq not found in PATH; only the bash operator surface (./bin/vnx) needs it",
    ))
    shellcheck = shutil.which("shellcheck")
    results.append(Check(
        name="tool:shellcheck",
        status=PASS if shellcheck else WARN,
        detail=shellcheck or "shellcheck not found in PATH; shell lint checks will emit tool_unavailable warnings",
    ))
    # Worker CLIs the dispatch lanes drive as subprocesses (audit high #7). WARN, not FAIL: an
    # operator may use a non-Claude lane, but `vnx dispatch-agent` fails at spawn if NONE is present.
    worker_clis = ("claude", "codex", "gemini", "kimi")
    found_workers = [c for c in worker_clis if shutil.which(c)]
    results.append(Check(
        name="tool:worker-cli",
        status=PASS if found_workers else WARN,
        detail=(
            f"found: {', '.join(found_workers)}" if found_workers
            else "no worker CLI (claude/codex/gemini/kimi) on PATH; `vnx dispatch-agent` will fail at "
                 "spawn. Install + authenticate the lane you use (default: claude)."
        ),
        stage="holds",
    ))
    return results


def _check_project_git(project_dir: Path) -> Check:
    """F9: can a dispatch with the default base (origin/main) start in this folder?"""
    state = git_readiness.check_git(project_dir, "origin/main")
    if state.reason == git_readiness.OK:
        return Check("project:git", PASS, state.headline)
    return Check("project:git", WARN, state.one_line,  # never FAIL: doctor exits 0 right after init
                 "unmeasured" if state.reason == git_readiness.UNMEASURED else "holds")


CLAUDE_CLI_PROBE = "scripts/probe_claude_cli.sh"
CLAUDE_CLI_MEASUREMENTS_DOC = "docs/operations/CLAUDE_CLI_MEASUREMENTS.md"
_VERSION_RE = re.compile(r"\d+\.\d+\.\d+")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _claude_cli_version() -> "str | None":
    """The installed ``claude --version`` as x.y.z, or None when it cannot be read."""
    if not shutil.which("claude"):
        return None
    try:
        proc = subprocess.run(
            ["claude", "--version"], capture_output=True, text=True, timeout=15, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    match = _VERSION_RE.search(proc.stdout or "")
    return match.group(0) if match else None


def _read_claude_cli_rows(doc: Path) -> "list[tuple[str, str, str]]":
    """(version, outcome, sha256-cell) of every dated table row, in file order."""
    rows: list[tuple[str, str, str]] = []
    for line in doc.read_text(encoding="utf-8").splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) == 4 and _DATE_RE.fullmatch(cells[0]):
            rows.append((cells[1], cells[2], cells[3]))
    return rows


def _claude_cli_row_problem(row: "tuple[str, str, str]") -> "str | None":
    """Why the newest row is not a measurement, or None when it is one."""
    _version, outcome, sha = row
    if outcome not in ("ja", "nee"):
        return f"outcome '{outcome}' is not ja or nee"
    if not _SHA256_RE.fullmatch(sha):
        return "no probe sha256"
    return None


def _check_claude_cli(engine_root: "Path | None" = None, installed: "str | None" = None) -> Check:
    """WARN when the newest measured CLI behaviour is not for the installed version.

    A WARNING on a version change is a reminder, not a behaviour measurement:
    only a row with outcome ja/nee and the probe's sha256 counts. Everything
    else (no doc, no row, bad row, other version) stays a WARN that names the
    script that re-measures. Without ``claude`` on PATH there is nothing to
    compare (``tool:worker-cli`` covers that), so the check passes with the reason.
    """
    name = "claude-cli"
    hint = f"run {CLAUDE_CLI_PROBE} --append (T0/operator only)"
    version = installed if installed is not None else _claude_cli_version()
    if version is None:
        return Check(name, PASS, "claude not on PATH or version unreadable: nothing to compare")
    doc = (engine_root or _engine.engine_root()) / CLAUDE_CLI_MEASUREMENTS_DOC
    try:
        rows = _read_claude_cli_rows(doc)
    except (OSError, UnicodeDecodeError):
        return Check(name, WARN, f"claude {version}: {CLAUDE_CLI_MEASUREMENTS_DOC} unreadable; {hint}")
    if not rows:
        return Check(name, WARN, f"claude {version} has no measurement row; {hint}")
    measured = rows[-1][0]
    if measured != version:
        return Check(name, WARN, f"installed claude {version}, last measured {measured}; {hint}")
    problem = _claude_cli_row_problem(rows[-1])
    if problem:
        return Check(name, WARN, f"claude {version} row is not a measurement ({problem}); {hint}")
    return Check(name, PASS, f"claude {version} measured: cell B {rows[-1][1]}")


def _check_directories(project_dir: Path, data_root: Path) -> list[Check]:
    results = []

    vnx_dir = project_dir / ".vnx"
    results.append(Check(
        name="dir:.vnx",
        status=PASS if vnx_dir.is_dir() else FAIL,
        detail=str(vnx_dir) if vnx_dir.is_dir() else ".vnx/ missing — run `vnx init`",
    ))

    # PR-PIP-2: the runtime data tree lives under the resolved state root
    # (a user-data-dir for pip installs), no longer project-local .vnx-data.
    results.append(Check(
        name="dir:data-root",
        status=PASS if data_root.is_dir() else FAIL,
        detail=str(data_root) if data_root.is_dir()
        else f"runtime data root missing ({data_root}) — run `vnx init`",
    ))

    results.append(_check_agents(project_dir))

    return results


def _check_agents(project_dir: Path) -> Check:
    """Count agents across the FULL resolution chain ``dispatch_agent`` uses.

    A project-local ``agents/`` folder is only one tier of the chain
    ``_resolve_agent_claude_md`` walks (project agents/, project examples/,
    engine agents/, engine examples/). Reading only the project-local dir
    made doctor WARN "agents/ directory not found" for engine-fleet-only
    projects that dispatch perfectly fine — WARN only when the full chain
    yields zero agents.
    """
    try:
        _engine.ensure_engine_on_path()
        from agent_resolver import list_available_agents
        agents = list_available_agents(project_dir, engine_root=_engine.engine_root())
    except Exception as exc:
        logger.warning("doctor: agent enumeration failed: %s", exc)
        return Check(
            name="agents",
            status=WARN,
            detail=f"could not enumerate agents: {exc}",
        )

    if not agents:
        return Check(
            name="agents",
            status=WARN,
            detail="no agents found in project agents/, project examples/, engine agents/, or engine examples/",
        )

    by_source: dict[str, int] = {}
    for agent in agents:
        by_source[agent.source] = by_source.get(agent.source, 0) + 1
    breakdown = ", ".join(f"{count} {source}" for source, count in sorted(by_source.items()))
    return Check(
        name="agents",
        status=PASS,
        detail=f"{len(agents)} agent(s) resolvable ({breakdown})",
    )


def _read_project_pin(project_dir: Path) -> "tuple[str, Path | None]":
    """Locate and read the ``.vnx-version`` pin the startup re-exec would honor.

    Walks UP from ``project_dir`` the same way ``_reexec._find_pin_dir`` does
    — nearest ancestor wins, bounded at the resolved home directory
    (exclusive) — so doctor's ``pin`` field matches what ``vnx`` actually
    honors when run from a SUBDIRECTORY of a pinned project, not just a pin
    file sitting directly in ``project_dir`` (OI-1679). Delegates the walk to
    ``_find_pin_dir`` instead of reimplementing it, so the two never drift.
    When the pin sits directly in ``project_dir`` this still agrees with
    ``cat .vnx-version`` (OI-914).

    Returns ``(pin, pin_dir)``: the raw first line and the ancestor directory
    it came from, ``("unset", None)`` when no ancestor within the boundary
    carries a usable pin file (absent everywhere walked, or present but
    empty), or ``("error", pin_dir)`` when a pin file is found but cannot be
    read.
    """
    try:
        start = project_dir.expanduser().resolve()
    except OSError:
        return "unset", None
    pin_dir = _find_pin_dir(start)
    if pin_dir is None:
        return "unset", None
    pin_file = pin_dir / PIN_FILE_NAME
    try:
        text = pin_file.read_text(encoding="utf-8").strip()
    except OSError as exc:
        logger.warning("doctor: cannot read pin file %s: %s", pin_file, exc)
        return "error", pin_dir
    if not text:
        return "unset", None
    return text.splitlines()[0], pin_dir


def _resolve_active_version(central_path: Path) -> str:
    """The version dir the ``current`` symlink actually points at.

    This is what loads absent a pin re-exec — NOT the project's ``.vnx-version``
    pin intent. Reported separately from ``pin`` so a pin that is not honored is
    visible instead of the two silently disagreeing under one label.
    """
    try:
        if central_path.is_symlink():
            return central_path.resolve().name
    except OSError as exc:
        logger.warning("doctor: cannot resolve central_path symlink: %s", exc)
        return "unresolved"
    return central_path.name


def _check_central_install_marker(central_path: Path) -> "str | None":
    """Return a detail fragment if the resolved central version dir lacks a
    valid `.vnx-install-mode=central` marker, else None.

    ``central_path`` is the ``~/.vnx-system/current`` symlink; resolving it
    gives the actual version dir (e.g. ``~/.vnx-system/versions/edge``) that
    ``_is_central_install()`` in ``scripts/lib/vnx_paths.py`` inspects. A
    missing/invalid marker there makes that resolver misread the install as a
    standalone dev checkout and collapse PROJECT_ROOT onto the shared code tree.
    """
    try:
        version_dir = central_path.resolve()
    except OSError:
        return "install-mode marker: cannot resolve version dir"
    marker = version_dir / ".vnx-install-mode"
    if not marker.is_file():
        return f"install-mode marker missing at {marker}"
    try:
        content = marker.read_text(encoding="utf-8").strip()
    except OSError as exc:
        return f"install-mode marker unreadable ({exc})"
    if content != "central":
        return f"install-mode marker invalid (content={content!r}, expected 'central')"
    return None


def _check_install_mode(project_dir: Path) -> Check:
    """Detect embedded vs central VNX install mode and report pin vs active.

    In central mode the check reports two values that OI-914 found conflated
    under one "pin" label:
      * ``pin`` — the ``.vnx-version`` pin the startup re-exec would honor,
        found the same way ``_reexec._find_pin_dir`` finds it: walking UP
        from ``project_dir`` toward (not including) $HOME. Matches
        ``cat .vnx-version`` when the pin sits directly in ``project_dir``,
        and also catches a pin inherited from a parent when doctor runs from
        a subdirectory of the project;
      * ``active`` — the version dir the ``current`` symlink resolves to
        (what actually runs absent a re-exec).
    A ``pin`` that is not ``"unset"`` and does not equal ``active`` is a split
    install (OI-1678): the engine code a pinned project expects differs from
    the engine code that is actually active. WARN, naming both versions and
    the path the pin was read from (OI-1679).

    Comparison note (fix-forward on OI-1678, glm-gate finding): ``pin`` and
    ``active`` are compared through ``_reexec._normalize_version`` — the
    exact same normalization the startup re-exec applies (in
    ``_resolve_pinned_dir`` / ``_warn_unhonored_pin``) before it
    decides whether a pin is honored, reused here rather than reimplemented
    so the two can never drift apart. Without it a pin written without the
    decorative ``v`` (e.g. ``1.5.0``) that names the SAME install as a
    ``v``-prefixed ``active`` (e.g. ``v1.5.0``) — an install re-exec WOULD
    honor — was reported here as a mismatch: the inverse of the OI-1678 bug,
    a false WARN instead of a missed one. This is still only a normalized
    VERSION-STRING comparison, not the full identity check
    ``_maybe_reexec_pinned`` performs when it actually decides to re-exec:
    that resolves the pin to a directory under ``versions/`` (trying several
    candidate spellings) and compares the RESOLVED PATH against the running
    engine root, which also catches a symlink escape, a custom store root, or
    two differently-spelled dirs that happen to resolve to the same install
    — none of which a string compare can see. ``pin`` and ``active``
    normalizing equal is strong evidence of the same install, not proof of
    it.

    Blind spot (OI-1679): the walk only climbs ANCESTORS of ``project_dir``.
    A SIBLING directory — e.g. a build worktree checked out next to the
    project root instead of nested under it — does not inherit the pin and
    is invisible to this check; run doctor from inside that worktree to see
    its own pin/active split.
    """
    embedded_path = project_dir / ".claude" / "vnx-system"
    central_path = Path.home() / ".vnx-system" / "current"

    central_active = (central_path / "scripts").is_dir()
    embedded_active = (embedded_path / "scripts").is_dir()

    if central_active:
        pin, pin_dir = _read_project_pin(project_dir)
        active = _resolve_active_version(central_path)
        marker_issue = _check_central_install_marker(central_path)
        if pin == "error":
            return Check(
                name="install:mode",
                status=WARN,
                detail=(
                    f"mode: central, pin: error (cannot read "
                    f"{project_dir / PIN_FILE_NAME} — check permissions), active: {active}"
                ),
                stage="unmeasured",
            )
        warnings: "list[str]" = []
        if marker_issue is not None:
            warnings.append(marker_issue)
        if pin != "unset" and _normalize_version(pin) != _normalize_version(active):
            pin_path = pin_dir / PIN_FILE_NAME if pin_dir is not None else project_dir / PIN_FILE_NAME
            warnings.append(
                f"pin not honored: {pin_path} pins {pin} but active is {active} "
                "(checked only from this directory up to $HOME — a sibling "
                "directory such as a build worktree is not covered by this check "
                "and must be doctored separately)"
            )
        if warnings:
            return Check(
                name="install:mode",
                status=WARN,
                detail=f"mode: central, pin: {pin}, active: {active}, {'; '.join(warnings)}",
            )
        return Check(
            name="install:mode",
            status=PASS,
            detail=f"mode: central, pin: {pin}, active: {active}",
        )
    if embedded_active:
        return Check(
            name="install:mode",
            status=PASS,
            detail=f"mode: embedded, path: {embedded_path}",
        )

    # PR-PIP-2: pip-installed engine — vnx_cli ships scripts/ + schemas/ as
    # site-packages siblings. Detect that layout so a wheel install reports a
    # recognized (healthy) mode instead of "no VNX install detected".
    engine_root = _engine.engine_root()
    engine_has_scripts = (engine_root / "scripts").is_dir()
    if engine_has_scripts and _engine.is_packaged_install(engine_root):
        return Check(
            name="install:mode",
            status=PASS,
            detail=f"mode: packaged (site-packages), engine: {engine_root}",
        )
    if engine_has_scripts and (engine_root / "pyproject.toml").is_file():
        return Check(
            name="install:mode",
            status=PASS,
            detail=f"mode: source (dev checkout), engine: {engine_root}",
        )
    return Check(
        name="install:mode",
        status=WARN,
        detail="no VNX install detected (no embedded, central, packaged, or source scripts/ tree found)",
        stage="unmeasured",
    )


def _resolve_running_release(project_dir: Path) -> "tuple[Path | None, str]":
    """The release this project runs: its ``.vnx-version`` pin, else ``current``.

    Returns ``(path, source)``, or ``(None, "")`` when the project pins nothing and
    this machine has no central install. A pin naming no existing version dir falls
    through to ``current``. Never falls back to ``_engine.engine_root()``: a dev
    checkout at an untagged HEAD is not a release.
    """
    central = Path.home() / ".vnx-system"
    pin, _pin_dir = _read_project_pin(project_dir)
    if pin not in ("unset", "error"):
        pinned = _resolve_pinned_dir(central / "versions", pin)
        if pinned is not None:
            return pinned, f".vnx-version pin {pin}"
    current = central / "current"
    if current.is_dir():
        return current, f"current -> {_resolve_active_version(current)}"
    return None, ""


def _check_release_main_drift(project_dir: Path) -> Check:
    """FAIL when the running release lacks commits ``origin/main`` already has.

    Blocking, never a WARN (tiebreaker 2026-10-25, ``plan-tiebreak-fleet-release-
    and-rollout``): a WARN would let ``vnx doctor`` exit 0 while the fleet runs a
    release dozens of commits behind main. A git command that fails is a FAIL
    naming the command — a failed measurement is not a pass. Only a release that
    legitimately cannot be compared (not a git checkout, no local main ref, a
    release ref the checkout does not know) reports ``skipped: <reason>``; this
    check never fetches.
    """
    release_dir, source = _resolve_running_release(project_dir)
    if release_dir is None:
        return Check("release:main-drift", PASS, "skipped: no release to compare "
                     "(no .vnx-version pin and no ~/.vnx-system/current on this machine)")
    try:
        _engine.ensure_engine_on_path()
        from release_drift import NON_BLOCKING_STATUSES, measure, render_detail

        drift = measure(release_dir, main_repo=_engine.engine_root())
    except Exception as exc:  # fail-closed: cannot measure is not measured clean
        return Check("release:main-drift", FAIL,
                     f"release drift of {release_dir} ({source}) could not be measured ({exc})")
    # PASS on level or a documented skip; BEHIND blocks, and so does a failed
    # measurement — or any status this doctor does not know (fail-closed).
    status = PASS if drift.status in NON_BLOCKING_STATUSES else FAIL
    return Check("release:main-drift", status, f"{render_detail(drift)} (release dir from {source})")


def _check_state_root_location(data_root: Path) -> Check:
    """WARN if the runtime state root resolves inside the (immutable) package.

    PR-PIP-2 mitigation of the "state in immutable package" risk: a pip install
    must not write runtime state under site-packages or VNX_HOME. If it does,
    point the operator at VNX_DATA_HOME / the central default.
    """
    engine_root = _engine.engine_root()
    candidates = [engine_root]
    env_home = os.environ.get("VNX_HOME")
    if env_home:
        candidates.append(Path(env_home).expanduser())

    def _within(child: Path, parent: Path) -> bool:
        try:
            child.resolve().relative_to(parent.resolve())
            return True
        except (ValueError, OSError):
            return False

    root_str = str(data_root)
    in_site_packages = "site-packages" in root_str or "dist-packages" in root_str
    in_engine = any(_within(data_root, c) for c in candidates)

    if in_site_packages or in_engine:
        return Check(
            name="state:location",
            status=WARN,
            detail=(
                f"runtime state root resolves inside the package/VNX_HOME ({data_root}) "
                "— set VNX_DATA_HOME or the default "
                "(~/.vnx-data/<project_id>) to keep state writable and out of the wheel"
            ),
        )
    return Check(
        name="state:location",
        status=PASS,
        detail=f"runtime state root outside the package: {data_root}",
    )


def _check_legacy_store(project_id: str, central_dir: Path) -> Check:
    """Report a pre-#1437 XDG store of this project (read-only, nothing moved).

    Before PR #1437 (2026-10-08) ``vnx init`` put the runtime store in the
    pre-#1437 XDG data-home store (see ``legacy_store_path``); no resolver
    reads that location any more, so an upgraded operator keeps an abandoned
    copy with nothing pointing at it. WARN only when it is the project's *only*
    store: alongside a central ``~/.vnx-data/<id>`` store it is inert history
    (PASS, path named), and a directory without ``state/runtime_coordination.db``
    is an empty skeleton, not a store (PASS). Relocating one is
    ``vnx migrate --relocate-legacy``; this check never writes, moves or
    deletes anything.
    """
    name = "store:legacy-xdg"
    try:
        _engine.ensure_engine_on_path()
        from legacy_store_path import legacy_data_home, legacy_store_for
    except Exception as exc:  # vnx-silent-except: surfaced in the check detail, never swallowed
        return Check(name, WARN, f"could not load the legacy XDG store probe: {exc}")

    legacy = legacy_store_for(project_id)
    if legacy is None:
        skeleton = legacy_data_home() / project_id
        if skeleton.is_dir():
            return Check(name, PASS, f"legacy XDG skeleton {skeleton} has no "
                        "state/runtime_coordination.db — not a store, nothing to move")
        return Check(name, PASS, f"no legacy XDG store for {project_id}")

    if central_dir.is_dir():
        return Check(name, PASS, f"a legacy XDG copy also exists at {legacy} "
                    f"(not used; active central store: {central_dir})")

    return Check(name, WARN, f"legacy XDG store {legacy} (holds "
                "state/runtime_coordination.db) is NOT used — this project's central "
                f"store {central_dir} does not exist, so the state there is invisible "
                "to every vnx command. Move it with "
                f"`vnx migrate --relocate-legacy --legacy-path {legacy} --project-id {project_id}` "
                "(it copies, nothing is deleted); runbook: "
                "docs/operations/LEGACY-XDG-STORE-MIGRATION.md")


def _check_store_split(project_dir: Path) -> Check:
    _engine.ensure_engine_on_path()
    from store_split_row import check_store_split

    return Check("store:split", *check_store_split(project_dir))


def _central_store_dir(project_id: str) -> Path:
    """Return ``~/.vnx-data/<project_id>`` — the central store this project uses.

    ``project_id`` comes from ``_engine.derive_project_id``, which only returns
    an id matching ``PROJECT_ID_RE``, so the resolver cannot refuse it.
    """
    _engine.ensure_engine_on_path()
    import vnx_paths

    return vnx_paths.resolve_central_data_dir(project_id)


def _lagging_pin_warn(embedded_resolved: Path, central_resolved: Path) -> Check | None:
    """WARN when the embedded link lands on an older release inside the store.

    A project that deliberately pins an older release (``.claude/vnx-system``
    -> ``versions/v1.7.5`` while ``current`` -> ``versions/v1.7.6``) resolves
    to a directory that lives inside the same central store. That is a pin
    that lags, not a second install: there is one store and one tree per
    release, so the dual-install FAIL and its "remove embedded install" advice
    would delete a working, intentional link.

    Returns ``None`` when the branch does not apply, so the caller keeps its
    existing FAIL for a real second install or a link outside the store. A
    link that resolves to ``versions/`` itself is not a pinned release and
    also falls through. Fail-closed: when the store's ``versions/`` dir cannot
    be resolved the caller's FAIL stands.
    """
    try:
        versions_resolved = (Path.home() / ".vnx-system" / "versions").resolve(strict=False)
    except OSError as exc:
        logger.warning("doctor: could not resolve central store versions dir: %s", exc)
        return None
    if embedded_resolved == versions_resolved:
        return None
    if not embedded_resolved.is_relative_to(versions_resolved):
        return None
    return Check(
        name="install:dual",
        status=WARN,
        detail=(
            f"lagging pin: linked to {embedded_resolved.name}, "
            f"current is {central_resolved.name} (not a dual install)"
        ),
    )


def _check_dual_install(project_dir: Path) -> Check:
    """Fail only on a genuine dual install: two DISTINCT real install trees.

    In a correctly configured central-mode consumer, ``.claude/vnx-system`` is a
    symlink into the central store (``~/.vnx-system/current`` -> a version dir).
    ``Path.is_dir()`` follows the symlink, so a naive "both have scripts/" test
    sees the SAME tree twice and reports a conflict that does not exist — and
    then advises a destructive repair that would delete the very symlink that
    makes central mode work (OI-1075).

    Resolution is the fix: resolve both sides to real paths and compare. A real
    embedded copy (a directory that is NOT a symlink into the central store,
    carrying its own ``scripts/``) still resolves to a distinct directory and
    still FAILs with the existing, correct advice. A link to an older release
    dir inside the same store is a lagging pin, not a conflict: it WARNs and
    names both versions instead.
    """
    embedded_path = project_dir / ".claude" / "vnx-system"
    central_path = Path.home() / ".vnx-system" / "current"

    embedded_active = (embedded_path / "scripts").is_dir()
    central_active = (central_path / "scripts").is_dir()

    if not embedded_active:
        # No embedded scripts/ tree is reachable. Distinguish a genuinely absent
        # embedded path from a dangling symlink so the operator gets a useful
        # verdict either way; neither is a dual-install conflict.
        if embedded_path.is_symlink() and not embedded_path.exists():
            resolved = embedded_path.resolve(strict=False)
            return Check(
                name="install:dual",
                status=WARN,
                detail=(
                    f"embedded symlink {embedded_path} is dangling "
                    f"(target {resolved} missing) — not a dual install conflict, "
                    "but central mode is broken until the link is repaired"
                ),
            )
        return Check(
            name="install:dual",
            status=PASS,
            detail="no dual install conflict",
        )

    if not central_active:
        return Check(
            name="install:dual",
            status=PASS,
            detail="no dual install conflict",
        )

    # Both sides have a reachable scripts/ tree. The embedded path may be a
    # symlink into the central store (the intended central-mode arrangement) or
    # a real second install. Resolve both to real directories and compare.
    try:
        embedded_resolved = embedded_path.resolve(strict=False)
        central_resolved = central_path.resolve(strict=False)
    except OSError as exc:
        # Pathological resolution failure — surface it rather than silently
        # passing; resolution is the basis of the comparison.
        return Check(
            name="install:dual",
            status=FAIL,
            detail=(
                f"dual install conflict: could not resolve paths to compare ({exc}) "
                f"— embedded at {embedded_path}, central at {central_path}"
            ),
        )

    if embedded_resolved == central_resolved:
        # The embedded path is a symlink (directly or transitively) into the
        # central store — that IS the intended central-mode arrangement, not a
        # conflict. Name the resolved version dir for the operator.
        return Check(
            name="install:dual",
            status=PASS,
            detail=(
                f"embedded symlink into central store: {embedded_resolved.name} "
                f"({embedded_resolved})"
            ),
        )

    # A link to older release dir INSIDE the same store is a lagging pin, not
    # a second install; that branch is split out to keep this function small.
    lagging_pin = _lagging_pin_warn(embedded_resolved, central_resolved)
    if lagging_pin is not None:
        return lagging_pin

    # Genuinely distinct installs: a real embedded directory with its own
    # scripts/, or a symlink pointing outside the central store entirely.
    return Check(
        name="install:dual",
        status=FAIL,
        detail=(
            f"dual install conflict: embedded at {embedded_path} "
            f"(resolves to {embedded_resolved}) AND central at {central_path} "
            f"(resolves to {central_resolved}) — "
            "remove embedded install before using central mode"
        ),
    )


def _check_schema_versions(data_root: Path) -> list[Check]:
    """Check PRAGMA user_version and runtime_schema_version on coordination databases."""
    state_dir = data_root / "state"
    db_specs = [
        ("runtime_coordination.db", MIN_RUNTIME_SCHEMA_VERSION),
        ("quality_intelligence.db", 0),
    ]
    results = []

    for db_name, min_version in db_specs:
        db_path = state_dir / db_name
        if not db_path.exists():
            results.append(Check(
                name=f"schema:{db_name}",
                status=WARN,
                detail=f"{db_name} not found (skipping schema check)",
                stage="unmeasured",
            ))
            continue

        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            try:
                try:
                    row = conn.execute(
                        "SELECT version FROM runtime_schema_version ORDER BY applied_at DESC LIMIT 1"
                    ).fetchone()
                    legacy_version: int | None = int(row[0]) if row else None
                except sqlite3.OperationalError as e:
                    logger.warning(
                        "doctor: runtime_schema_version query failed: %s — falling back to PRAGMA", e
                    )
                    legacy_version = None

                pragma_version = conn.execute("PRAGMA user_version").fetchone()[0]
                effective = max(pragma_version, legacy_version or 0)

                if min_version > 0 and effective < min_version:
                    results.append(Check(
                        name=f"schema:{db_name}",
                        status=WARN,
                        detail=(
                            f"schema version {effective} < minimum {min_version} "
                            f"(PRAGMA user_version={pragma_version})"
                        ),
                    ))
                else:
                    results.append(Check(
                        name=f"schema:{db_name}",
                        status=PASS,
                        detail=f"schema version {effective} (PRAGMA user_version={pragma_version})",
                    ))
            finally:
                conn.close()
        except sqlite3.Error as exc:
            results.append(Check(
                name=f"schema:{db_name}",
                status=FAIL,
                detail=f"cannot open {db_name}: {exc}",
            ))

    return results


_BUILTIN_ROLES = frozenset({
    "backend-developer", "frontend-developer", "architect", "test-engineer",
    "security-engineer", "data-analyst", "devops-engineer", "fullstack-developer",
    "refactoring-expert", "python-expert", "intelligence-engineer", "database-engineer",
    "quality-engineer", "performance-engineer",
})


def _skill_resolvable(skill_ref: str, skill_dirs: list[Path]) -> bool:
    """Return True if skill_ref resolves in a known skill directory or is a builtin role."""
    if skill_ref in _BUILTIN_ROLES:
        return True
    for skill_dir in skill_dirs:
        for candidate in (f"{skill_ref}.md", f"{skill_ref}/SKILL.md", skill_ref):
            if (skill_dir / candidate).exists():
                return True
    return False


def _check_skill_coverage(project_dir: Path, data_root: Path, strict: bool = False) -> Check:
    """Audit skill/role refs in pending dispatches against resolvable skill directories."""
    dispatch_dir = data_root / "dispatches" / "pending"
    if not dispatch_dir.is_dir():
        return Check(
            name="skills:coverage",
            status=WARN,
            detail="pending dispatch directory not found (skipping skill coverage check)",
            stage="unmeasured",
        )

    skill_dirs: list[Path] = []
    for candidate in (
        project_dir / ".claude" / "skills",
        project_dir / ".claude" / "vnx-system" / "skills",
        Path.home() / ".vnx-system" / "current" / "skills",
        project_dir / ".vnx-overrides",
    ):
        if candidate.is_dir():
            skill_dirs.append(candidate)

    dispatch_files = list(dispatch_dir.glob("*.md")) + list(dispatch_dir.glob("*.txt"))
    missing: list[str] = []
    unreadable: list[dict] = []

    for df in dispatch_files:
        try:
            content = df.read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            logger.warning("doctor: cannot read dispatch %s: %s", df, e)
            unreadable.append({"path": str(df), "error": str(e)})
            continue
        for line in content.splitlines():
            stripped = line.strip()
            for prefix in ("role:", "skill:", "Role:", "Skill:"):
                if stripped.startswith(prefix):
                    ref = stripped[len(prefix):].strip().split()[0] if stripped[len(prefix):].strip() else ""
                    if ref and not _skill_resolvable(ref, skill_dirs):
                        missing.append(f"{df.name}:{ref}")

    if unreadable and strict:
        return Check(
            name="skills:coverage",
            status=FAIL,
            detail=f"cannot audit {len(unreadable)} dispatch(es): {', '.join(u['path'] for u in unreadable[:3])}",
        )

    if unreadable:
        return Check(
            name="skills:coverage",
            status=WARN,
            detail=f"cannot read {len(unreadable)} dispatch file(s) — skill audit incomplete",
            stage="unmeasured",
        )

    if missing:
        return Check(
            name="skills:coverage",
            status=WARN,
            detail=f"unresolvable skill ref(s): {', '.join(missing[:5])}",
        )
    return Check(
        name="skills:coverage",
        status=PASS,
        detail=f"all skill refs resolvable ({len(dispatch_files)} dispatch(es) scanned)",
    )


def _check_overrides(project_dir: Path) -> Check:
    """List contents of .vnx-overrides/ if present."""
    overrides_dir = project_dir / ".vnx-overrides"
    if not overrides_dir.is_dir():
        return Check(
            name="overrides",
            status=PASS,
            detail="no .vnx-overrides/ directory",
        )

    try:
        entries = sorted(overrides_dir.iterdir())
    except OSError as exc:
        return Check(
            name="overrides",
            status=WARN,
            detail=f"cannot list .vnx-overrides/: {exc}",
        )

    if not entries:
        return Check(
            name="overrides",
            status=PASS,
            detail=".vnx-overrides/ exists but is empty",
        )

    names = [e.name for e in entries[:10]]
    suffix = f" (+{len(entries) - 10} more)" if len(entries) > 10 else ""
    return Check(
        name="overrides",
        status=PASS,
        detail=f"{len(entries)} override(s): {', '.join(names)}{suffix}",
    )


def _parse_worktree_porcelain(output: str) -> list[dict]:
    """Parse git worktree list --porcelain into a list of dicts."""
    records: list[dict] = []
    current: dict = {}
    for line in output.splitlines():
        if not line.strip():
            if current:
                records.append(current)
                current = {}
        elif line.startswith("worktree "):
            current["worktree"] = line[9:].strip()
        elif line.startswith("HEAD "):
            current["HEAD"] = line[5:].strip()
        elif line.startswith("branch "):
            current["branch"] = line[7:].strip()
        elif line == "detached":
            current["detached"] = True
    if current:
        records.append(current)
    return records


def _check_worktree_orphans(project_dir: Path) -> list[Check]:
    """Detect worktrees whose .git or path no longer exists (orphan state)."""
    try:
        output = subprocess.check_output(
            ["git", "-C", str(project_dir), "worktree", "list", "--porcelain"],
            stderr=subprocess.DEVNULL,
            text=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        return [Check(
            name="worktrees:orphans",
            status=WARN,
            detail="git worktree list failed (not a git repo or git unavailable)",
        )]

    worktrees = _parse_worktree_porcelain(output)
    orphans: list[str] = []

    for wt in worktrees:
        wt_path = Path(wt.get("worktree", ""))
        if not wt_path.exists():
            orphans.append(f"{wt_path.name} (path gone)")

    if orphans:
        return [Check(
            name="worktrees:orphans",
            status=WARN,
            detail=f"{len(orphans)} orphan(s): {', '.join(orphans[:5])} — prune with `git worktree prune`",
        )]
    return [Check(
        name="worktrees:orphans",
        status=PASS,
        detail=f"{len(worktrees)} worktree(s) checked, none orphaned",
    )]


def _under_root(path: Path, root: Path) -> bool:
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path.absolute()
    return resolved == root or root in resolved.parents


@contextlib.contextmanager
def _project_store_env(project_dir: Path, data_root: Path):
    """Point engine code that takes no project argument at ``--project-dir``'s store (OI-3592).

    ``config_runtime.get`` otherwise derives the store from the place of the code, which
    in a package install is site-packages. The environment is restored on exit.
    """
    state_before = os.environ.get("VNX_STATE_DIR")
    project_before = os.environ.get("VNX_PROJECT_ID")
    os.environ["VNX_STATE_DIR"] = str(data_root / "state")
    os.environ["VNX_PROJECT_ID"] = _engine.derive_project_id(project_dir)
    try:
        yield
    finally:
        os.environ.pop("VNX_STATE_DIR", None)
        os.environ.pop("VNX_PROJECT_ID", None)
        if state_before is not None:
            os.environ["VNX_STATE_DIR"] = state_before
        if project_before is not None:
            os.environ["VNX_PROJECT_ID"] = project_before


def _check_worktree_roots(project_dir: Path, data_root: Path) -> list[Check]:
    """Per old worktree root: how many worktrees and claims still lie in it (ADR-101, SV-3a).

    An old root (a discovery root other than the create root) may only drop out of
    ``discovery_roots`` when both counts are zero. A location that cannot be resolved, a failed
    ``git worktree list`` and a claim that cannot be read are failures: an unmeasured root never
    reads as an empty one.
    """
    def _result(status: str, detail: str) -> list[Check]:
        return [Check(name="worktrees:roots", status=status, detail=detail)]

    try:
        _engine.ensure_engine_on_path()
        from dispatch_worktree_isolation import claims_dir_for_state_dir
        from worktree_discovery import WorktreeLocationError, discovery_roots
    except Exception as exc:
        return _result(FAIL, f"could not load the worktree location modules: {exc}")

    try:
        with _project_store_env(project_dir, data_root):
            roots = discovery_roots(project_dir)
    except WorktreeLocationError as exc:
        return _result(FAIL, str(exc))
    create_root, old_roots = roots[0], roots[1:]
    if not old_roots:
        return _result(PASS, f"create root {create_root}; no old root still holds worktrees or claims")

    try:
        output = subprocess.check_output(
            ["git", "-C", str(project_dir), "worktree", "list", "--porcelain"],
            stderr=subprocess.DEVNULL, text=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError, OSError) as exc:
        return _result(FAIL, f"git worktree list failed, old roots not measured: {exc}")
    worktree_paths = [Path(w["worktree"]) for w in _parse_worktree_porcelain(output) if w.get("worktree")]

    claim_paths: list[Path] = []
    claims_dir = claims_dir_for_state_dir(data_root / "state")
    try:
        claim_files = sorted(claims_dir.glob("*.json")) if claims_dir.is_dir() else []
    except OSError as exc:
        return _result(FAIL, f"claims dir {claims_dir} not readable: {exc}")
    for claim_file in claim_files:
        try:
            claimed = json.loads(claim_file.read_text(encoding="utf-8")).get("worktree_path")
        except (OSError, ValueError, AttributeError) as exc:
            return _result(FAIL, f"claim {claim_file.name} not readable, old roots not measured: {exc}")
        if not isinstance(claimed, str) or not claimed:
            return _result(FAIL, f"claim {claim_file.name} has no worktree_path, old roots not measured")
        claim_paths.append(Path(claimed))

    parts = []
    for root in old_roots:
        trees = sum(1 for path in worktree_paths if _under_root(path, root))
        claims = sum(1 for path in claim_paths if _under_root(path, root))
        verdict = "may drop" if trees == 0 and claims == 0 else "cannot drop"
        parts.append(f"{root}: {trees} worktree(s), {claims} claim(s) — {verdict}")
    return _result(PASS, f"create root {create_root}; old root " + "; old root ".join(parts))


def _check_active_drain(data_root: Path) -> Check:
    """Count in-flight dispatches in runtime_coordination.db; advise drain if > 0."""
    db_path = data_root / "state" / "runtime_coordination.db"
    if not db_path.exists():
        return Check(
            name="drain:active",
            status=PASS,
            detail="runtime_coordination.db not found (no dispatches to drain)",
        )

    active_states = ("queued", "claimed", "delivering", "accepted", "running")
    placeholders = ", ".join("?" * len(active_states))

    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            row = conn.execute(
                f"SELECT COUNT(*) FROM dispatches WHERE state IN ({placeholders})",
                active_states,
            ).fetchone()
            count = int(row[0]) if row else 0
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return Check(
            name="drain:active",
            status=WARN,
            detail=f"could not query coordination db: {exc}",
        )

    if count > 0:
        return Check(
            name="drain:active",
            status=WARN,
            detail=(
                f"{count} active dispatch(es) still in flight — "
                "drain before centralization migration"
            ),
        )
    return Check(
        name="drain:active",
        status=PASS,
        detail="no active dispatches",
    )


def _check_hook_paths(project_dir: Path) -> Check:
    """WARN for hook commands in .claude/settings.json that reference missing files.

    Delegates to hookpin_check.check_project_hook_pins (OI-1123) instead of a second
    resolver. The prior in-repo version skipped existence-checking any absolute path
    outside project_dir before touching the filesystem — scoped to the embedded-layout
    bug it was built for (#1073), not fabric pins. A fabric hook IS an absolute path
    outside the project by design (``~/.vnx-system/versions/<v>/...``), so that skip
    silently exempted exactly the pins most likely to go dead on a version rotation:
    PASS on two confirmed-dead mission-control pins instead of catching them.
    """
    def _result(status: str, detail: str) -> Check:
        return Check(name="hooks:path-resolution", status=status, detail=detail)

    settings_path = project_dir / ".claude" / "settings.json"
    if not settings_path.is_file():
        return _result(PASS, "no .claude/settings.json found; skipping hook path check")

    try:
        json.loads(settings_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return _result(WARN, f".claude/settings.json is unparseable ({exc}); hook paths cannot be audited")._replace(stage="unmeasured")

    try:
        _engine.ensure_engine_on_path()
        from hookpin_check import check_project_hook_pins, STATUS_MISSING, STATUS_UNRESOLVED
    except Exception as exc:
        return _result(WARN, f"could not load hookpin_check module: {exc}")._replace(stage="unmeasured")

    findings = check_project_hook_pins(project_dir.resolve())
    missing = [f for f in findings if f.status == STATUS_MISSING]
    unresolved = [f for f in findings if f.status == STATUS_UNRESOLVED]

    if missing:
        descriptions = "; ".join(f"{f.raw_path} ({f.event}) -> {f.resolved_path}" for f in missing)
        return _result(WARN, f"{len(missing)} referenced hook script(s) missing: {descriptions}")

    if unresolved:
        # A locally-assigned shell var (e.g. `ROOT=$(...)` earlier in the same command,
        # this repo's own settings.json convention) is a real, live pin the resolver
        # cannot verify — not a defect. PASS, not WARN: this check exists to catch
        # confirmed-dead pins, and warning on an unprovable blind spot would make it
        # cry wolf on every project using this idiom instead of surfacing real drift.
        checked_ok = len(findings) - len(unresolved)
        return _result(PASS, (
            f"{checked_ok} of {len(findings)} configured hook pin(s) confirmed resolving; "
            f"{len(unresolved)} unresolved (not checked, not confirmed dead)"
        ))

    if not findings:
        return _result(PASS, "no hooks section in .claude/settings.json")

    return _result(PASS, "all referenced hook script paths resolve")


def _check_user_guard() -> Check:
    """The T0 context guard at user level: every account has the four entries, ``current``
    carries the shim and the guard, and every registry project with a T0 folder is covered.

    Delegates to ``guard_check.run_check`` (the same report ``vnx guard check`` prints) so the
    two cannot disagree. A machine with no Claude Code account directory has nothing to check.
    """
    def _result(status: str, detail: str) -> Check:
        return Check(name="guard:user-level", status=status, detail=detail)

    try:
        _engine.ensure_engine_on_path()
        import guard_check
        import guard_install
    except Exception as exc:
        return _result(WARN, f"could not load guard_check module: {exc}")

    home = Path.home()
    if not guard_install.discover_accounts(home):
        return _result(PASS, "no Claude Code account directory; user-level guard not applicable")
    if not guard_install.guard_installed_anywhere(home):
        return _result(WARN, "no account has the complete user-level T0 guard and project settings no "
                             "longer register it; run `vnx guard install`")
    report = guard_check.run_check(home=home)
    if report.ok:
        covered = sum(1 for acc in report.accounts for _ in acc.coverage)
        return _result(PASS, f"{len(report.accounts)} account(s) covered, "
                             f"{covered} project/account pair(s) checked")
    return _result(WARN, f"{report.problems[0]} ({len(report.problems)} finding(s); "
                         "run `vnx guard check`)")


def _ledger_health_job(data_root: Path, project_id: str) -> tuple[str, str]:
    """(launchd Label, err log path) of the job that should write this project's beacon.

    The project id comes from the caller, else from the environment, else from the
    store dir name (``~/.vnx-data/<project_id>``), so a detail never names a bare
    Label (OI-1942: the job is per project).
    """
    pid = project_id or ""
    if not pid:
        env_pid = (os.environ.get("VNX_PROJECT_ID") or "").strip()
        pid = env_pid if _engine._PROJECT_ID_RE.match(env_pid) else Path(data_root).name
    return f"com.vnx.ledger-health.{pid}", f"/tmp/vnx-ledger-health-{pid}.err"


def _ledger_stale_finding(beacon: dict, job_label: str, job_err: str) -> str:
    """Return the stale-beacon finding text naming the beacon age, window, job and err log."""
    age = beacon.get("age_seconds")
    age_str = f"{round(age / 3600, 1)}h" if isinstance(age, (int, float)) else "?"
    window = beacon.get("expected_interval_seconds")
    window_str = f"{round(window / 3600, 1)}h" if isinstance(window, (int, float)) else "?"
    return (
        f"beacon is stale ({age_str} old, window {window_str}): job {job_label} "
        f"is not running or failing, see {job_err}"
    )


def _ledger_check_findings(beacon: dict) -> list[str]:
    """Return the findings from the beacon's receipt_coverage, open_outcomes and chain_status checks, in that order."""
    findings: list[str] = []
    details = beacon.get("details") or {}
    if not isinstance(details, dict):
        details = {}
    checks = details.get("checks") or {}
    if not isinstance(checks, dict):
        checks = {}

    coverage = checks.get("receipt_coverage") or {}
    if coverage.get("status") == "finding":
        findings.append(
            f"{coverage.get('missing_receipt_count', '?')} dispatch(es) in the register "
            "have no matching receipt"
        )
    elif coverage.get("status") == "SKIPPED_UNVERIFIED":
        findings.append(f"receipt coverage unmeasurable: {coverage.get('reason', '?')}")

    open_outcomes = checks.get("open_outcomes") or {}
    if open_outcomes.get("status") == "finding":
        ids = open_outcomes.get("stale_dispatch_ids") or []
        first = ", ".join(str(i) for i in ids) if isinstance(ids, list) else "?"
        findings.append(
            f"{open_outcomes.get('stale_count', '?')} open outcome(s) older than "
            f"{open_outcomes.get('stale_threshold_hours', '?')}h without a T0 decision "
            f"(of {open_outcomes.get('open_count', '?')} open; first: {first or '?'}) "
            "— receipt_query.py open-outcomes / decide"
        )
    elif open_outcomes.get("status") == "SKIPPED_UNVERIFIED":
        findings.append(f"open outcomes unmeasurable: {open_outcomes.get('reason', '?')}")

    chain = checks.get("chain_status") or {}
    if chain.get("status") == "finding":
        findings.append(
            f"receipts ledger is {chain.get('chain_state', '?')} while VNX_HASH_CHAIN_REQUIRED "
            "is configured on"
        )
    elif chain.get("status") == "SKIPPED_UNVERIFIED":
        findings.append(f"chain-status unmeasurable: {chain.get('reason', '?')}")
    return findings


def _check_ledger_health(data_root: Path, project_id: str = "") -> Check:
    """WARN from the ledger_health beacon: dispatches without a receipt, open
    outcomes waiting past the threshold for a T0 decision, or a ledger that is
    unchained while VNX_HASH_CHAIN_REQUIRED is configured on.

    Delegates entirely to two existing modules instead of a third resolver
    or threshold set: ``health_beacon.all_beacons`` (the same staleness/
    corrupt classification every other subsystem beacon uses —
    ``vnx_cli/commands/subsystems.py``) reads the beacon file itself, and
    ``ledger_health.COMPONENT_NAME`` names it — the actual coverage/open-outcome/
    chain thresholds live only in ``scripts/ledger_health.py``. Mirrors
    ``_check_hook_paths``'s delegation to ``hookpin_check``.

    The beacon is written by the per-project launchd job
    ``com.vnx.ledger-health.<project_id>`` (OI-1409 driver, per-project and
    RunAtLoad since OI-1942). An absent or stale beacon therefore means that
    job is not installed, displaced or failing, and the detail names the job
    and its err log. Both stay WARN (never FAIL): a project that has not been
    reinstalled yet is not broken, but it is not measured either.
    """
    def _result(status: str, detail: str) -> Check:
        return Check(name="ledger:health", status=status, detail=detail)

    try:
        _engine.ensure_engine_on_path()
        from health_beacon import all_beacons
        from ledger_health import COMPONENT_NAME
    except Exception as exc:
        return _result(WARN, f"could not load ledger_health/health_beacon module: {exc}")

    job_label, job_err = _ledger_health_job(data_root, project_id)
    beacon = all_beacons(data_root).get(COMPONENT_NAME)
    if beacon is None:
        return _result(
            WARN,
            f"no ledger-health beacon: the job {job_label} (RunAtLoad) should have written one "
            f"— check `launchctl list | grep {job_label}` and {job_err}; install with "
            f"`bash scripts/launchd/reload_plist.sh com.vnx.ledger-health <project-id>`",
        )

    health = beacon.get("health", "unknown")
    if health == "corrupt":
        return _result(WARN, f"ledger-health beacon is corrupt/unreadable: {beacon.get('error', '?')}")

    findings: list[str] = []
    if health == "stale":
        findings.append(_ledger_stale_finding(beacon, job_label, job_err))
    findings.extend(_ledger_check_findings(beacon))

    if health == "fail" and not findings:
        findings.append(
            "ledger-health beacon reports fail, but no findings could be derived from its "
            "details — inspect the beacon directly"
        )

    if findings:
        return _result(WARN, "; ".join(findings))
    return _result(PASS, "receipt coverage, open outcomes, and chain status all healthy")


_BEACON_NAMES_SHOWN = 8


def _beacon_span(seconds: object) -> str:
    """Display text of an age or an interval: hours below two days, else days."""
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        return "unknown"
    return f"{seconds / 3600:.1f}h" if abs(seconds) < 2 * 86400 else f"{seconds / 86400:.1f}d"


def _beacon_state(beacon: dict) -> str:
    """The reader's verdict; its overdue daily measurement (ADR-097: ``fail`` with a reason) reads as ``stale``."""
    if beacon.get("health") == "fail" and beacon.get("reason") == "no_measurement_36h":
        return "stale"
    return str(beacon.get("health"))


def _beacon_text(name: str, state: str, beacon: dict) -> str:
    if state == "absent":
        return f"{name} (absent, never written)"
    error = f": {str(beacon.get('error'))[:80]}" if state == "corrupt" else ""
    return (f"{name} ({state}, age {_beacon_span(beacon.get('age_seconds'))}, "
            f"expected every {_beacon_span(beacon.get('expected_interval_seconds'))}{error})")


def _capped(texts: list[str]) -> str:
    rest = len(texts) - _BEACON_NAMES_SHOWN
    return ", ".join(texts[:_BEACON_NAMES_SHOWN]) + (f" and {rest} more" if rest > 0 else "")


def _beacon_report(beacons: dict) -> tuple[str, str]:
    """(status, detail) over classified beacons. Only ``ok``, ``parked`` and ``unknown`` leave it at PASS."""
    groups: dict[str, list[str]] = {"parked": [], "unknown": [], "fail": [], "stopped": []}
    for state, name, beacon in sorted(((_beacon_state(b), str(n), b) for n, b in beacons.items()),
                                      key=lambda row: row[:2]):
        if state != "ok":
            group = state if state in groups else "stopped"
            groups[group].append(name if group == "parked" else _beacon_text(name, state, beacon))
    stopped, failing = groups["stopped"], groups["fail"]
    head = f"{len(stopped)} of {len(beacons)} stopped: {_capped(stopped)}" if stopped else (
        f"none of {len(beacons)} stopped")
    if groups["parked"]:
        head += f"; {len(groups['parked'])} parked by operator decision"
    if groups["unknown"]:  # event-driven: it owes no write between two events
        head += f"; event-driven without a recent write: {_capped(groups['unknown'])}"
    if failing:
        head += f"\n          fresh but reporting fail: {_capped(failing)}"
    return (WARN if stopped or failing else PASS), head


def _check_beacon_age(project_dir: Path, data_root: Path) -> Check:
    """Name every health beacon whose producer stopped (OI-3398); ``ledger_health`` has its own row.

    ``health_beacon.all_beacons`` is the only age rule. Which beacons must exist comes from the
    ``HealthBeacon(...)`` call sites under the project's own ``scripts/``: a project without any
    expects none. Nothing to read is a WARN that says ``skipped``, never a PASS.
    """
    def _result(status: str, detail: str) -> Check:
        return Check(name="health:beacons", status=status, detail=detail)

    try:
        _engine.ensure_engine_on_path()
        from beacon_register import expected_component_names, parked_component_names, read_beacon_register
        from health_beacon import all_beacons
        from ledger_health import COMPONENT_NAME

        folders = (data_root / "health", data_root / "state" / "health")
        if not any(folder.is_dir() for folder in folders):
            return _result(WARN, f"skipped: no health folder at {folders[0]}, no beacon was ever written")
        expected = expected_component_names(read_beacon_register(project_dir / "scripts"))
        beacons = all_beacons(data_root, expected=expected, parked=parked_component_names())
        if not beacons:
            return _result(WARN, f"skipped: no beacon in {folders[0]}")
        beacons.pop(COMPONENT_NAME, None)
        return _result(*_beacon_report(beacons))
    except Exception as exc:  # fail-closed: beacons that cannot be read are a WARN, never a PASS and never a crash
        return _result(WARN, f"unmeasured: {exc}")


def _check_health_beacons(project_dir: Path, data_root: Path) -> list[Check]:
    """The two beacon rows: the findings of ``ledger_health``, and the age of all the others."""
    return [_check_ledger_health(data_root, _engine.read_marker_project_id(project_dir) or ""),
            _check_beacon_age(project_dir, data_root)]


def _check_cost_ledger_files(data_root: Path) -> Check:
    """The cost ledger's own files in the store are known files, never strays (ADR-043 §6, K2a-3c).

    The ledger, its lock file ``events/provider_costs.lock`` (created by the
    first actor and never removed) and the spool with ``quarantine/``, as
    ``cost_ledger.ledger_files`` names them; ``LedgerFiles.findings`` is the
    reading the fabric's ``scripts/vnx_doctor.py`` shows as well. PASS when
    nothing waits, WARN otherwise. Read-only: nothing is created.
    """
    try:
        _engine.ensure_engine_on_path()
        from cost_ledger import ledger_files
        from provider_costs import costs_path_in
    except Exception as exc:
        return Check(name="cost-ledger", status=WARN, detail=f"could not load cost_ledger/provider_costs: {exc}")

    files = ledger_files(costs_path_in(data_root))
    findings = files.findings()
    if findings:
        return Check(name="cost-ledger", status=WARN,
                     detail=f"{'; '.join(findings)} ({files.summary()}); run `vnx costs replay` for what waits")
    return Check(name="cost-ledger", status=PASS, detail=f"known files: {files.summary()}")


def _check_project_id_refusals(data_root: Path) -> Check:
    """Refusals for an unresolved project id in the last 24 hours, per context (AG-1o)."""
    try:
        _engine.ensure_engine_on_path()
        from project_id_refusals import format_section, project_id_refusal_section
        status, detail = format_section(project_id_refusal_section(data_root))
    except Exception as exc:
        return Check(name="project-id-refusals", status=WARN, detail=f"could not read the counter: {exc}")
    return Check(name="project-id-refusals", status=WARN if status == "warn" else PASS, detail=detail)


def _check_launchd_agents(project_dir: Path) -> list[Check]:
    """FAIL per ``REQUIRED_PER_PROJECT_FAMILIES`` family missing this
    project's launchd instance — golf C, C3 (absence-is-loud, OI-1509/OI-1510).

    Before this check, ``scripts/launchd/launchd_project_scope.py`` (the
    per-project label guard #1769 shipped) had zero readers outside its own
    test file: the receipt processor and gate-obligation-runner could both
    be entirely absent from launchd and nothing in ``vnx doctor`` said so.
    Delegates entirely to that module's ``check_project_scope`` — never a
    second launchctl reader here — reusing its own injectable
    ``_run_real_launchctl_list`` so a test can monkeypatch the SAME function
    ``vnx doctor`` calls, not a doctor-local duplicate.
    """
    try:
        engine_root = _engine.ensure_engine_on_path()
        launchd_dir = Path(engine_root) / "scripts" / "launchd"
        if str(launchd_dir) not in sys.path:
            sys.path.insert(0, str(launchd_dir))
        import launchd_project_scope as lps
    except Exception as exc:
        return [Check("launchd:agents", WARN, f"could not load launchd_project_scope: {exc}")]

    if sys.platform != "darwin":
        return [Check("launchd:agents", WARN, "launchd is macOS-only — skipped on this platform")]

    project_id = _engine.read_marker_project_id(project_dir)
    if not project_id:
        return [Check(
            "launchd:agents",
            WARN,
            f"no {_engine.PROJECT_FILE_NAME} marker under {project_dir} — run "
            "`vnx init` before checking per-project launchd state",
        )]

    try:
        launchctl_output = lps._run_real_launchctl_list()
    except (OSError, lps.subprocess.SubprocessError, lps.LaunchctlListFailedError) as exc:
        return [Check(
            "launchd:agents", WARN,
            f"launchctl unavailable — cannot verify installed state: {exc}",
        )]

    result = lps.check_project_scope(launchd_dir, project_id, launchctl_output)
    installed_violations = result["installed_check"]["violations"]
    template_violations = result["template_check"]["violations"]
    missing_families = {
        v["family"] for v in installed_violations if v["kind"] == "missing_instance"
    }

    checks: list[Check] = []
    for family in lps.REQUIRED_PER_PROJECT_FAMILIES:
        expected_label = f"{family}.{project_id}"
        if family in missing_families:
            remedy = (
                f"send operating the request `vnx daily-metrics install --project-id {project_id}`"
                if family == "com.vnx.daily-metrics" else
                f"run `vnx init` or `bash scripts/launchd/reload_plist.sh {family}` to install it"
            )
            checks.append(Check(
                f"launchd:{family}",
                FAIL,
                f"{expected_label} is not loaded — {remedy}",
            ))
        else:
            checks.append(Check(f"launchd:{family}", PASS, f"{expected_label} is loaded"))

    # A collision-risk label (bare/malformed suffix) for a required family, or
    # a template that has drifted off the project-scoped contract, is real
    # signal (OI-1509) even when THIS project's own instance is present — but
    # it is not this project's own job being down, so WARN rather than FAIL.
    for v in installed_violations:
        if v["kind"] == "missing_instance":
            continue
        checks.append(Check(f"launchd:{v['family']}:{v['kind']}", WARN, v["detail"]))
    for v in template_violations:
        checks.append(Check(f"launchd:{v['family']}:{v['kind']}", WARN, v["detail"]))

    return checks


def _check_installed_plist_placeholders() -> list[Check]:
    """WARN per installed ``com.vnx.*.plist`` that still holds a ``${...}`` placeholder.

    Read-only. OI-1942: a plist written by a pre-d3944a52 ``reload_plist.sh``
    kept the literal ``VNX_PROJECT_ID=${VNX_PROJECT_ID}`` for five weeks and
    nothing re-checked installed files. Scans Label, ProgramArguments and
    EnvironmentVariables of every ``~/Library/LaunchAgents/com.vnx.*.plist``.
    """
    agents_dir = Path.home() / "Library" / "LaunchAgents"
    pattern = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*\}")
    checks: list[Check] = []
    for plist_path in sorted(agents_dir.glob("com.vnx.*.plist")):
        try:
            with open(plist_path, "rb") as fh:
                data = plistlib.load(fh)
        except (OSError, plistlib.InvalidFileException, ValueError, ExpatError) as exc:
            checks.append(Check(
                f"launchd:plist:{plist_path.stem}", WARN, f"{plist_path} is unreadable: {exc}",
            ))
            continue
        scanned = " ".join([
            str(data.get("Label", "")),
            " ".join(str(a) for a in (data.get("ProgramArguments") or [])),
            " ".join(f"{k}={v}" for k, v in (data.get("EnvironmentVariables") or {}).items()),
        ])
        leftovers = sorted(set(pattern.findall(scanned)))
        if leftovers:
            label = data.get("Label")
            checks.append(Check(
                f"launchd:plist:{plist_path.stem}",
                WARN,
                f"{plist_path} still holds {', '.join(leftovers)}: the job runs with a literal "
                "placeholder. Unload it, remove the file and reinstall with "
                f"`bash scripts/launchd/reload_plist.sh <template> <project-id>` (Label {label})",
            ))
    return checks


# Per-process memo of the embedded-path census (test-suite-kosten TSK-2). One
# AST sweep of scripts/lib costs 9-10 s; `vnx doctor` runs it once per call, and
# a process that doctors several times (tests, `vnx doctor` in a loop) paid it
# every time. The key is the resolved engine root plus (path, size, mtime_ns)
# for every file the census reads, so any tree change is a miss; there is no
# time limit. clear_embedded_path_cache() is how a caller forces a rescan.
_EMBEDDED_PATH_SCAN_CACHE: dict[tuple, "Check"] = {}


def clear_embedded_path_cache() -> None:
    """Forget every memoized embedded-path census in this process."""
    _EMBEDDED_PATH_SCAN_CACHE.clear()


def _embedded_path_scan_key(engine_root: Path, checker) -> tuple | None:
    """Cache key for the census: resolved root + (path, size, mtime_ns) per file.

    Mirrors ``checker.scan_dir``'s file set (``SCAN_DIR`` recursively, minus
    ``EXEMPT_FILES``) by stat only — never by parsing. ``None`` means a file
    could not be stat'ed, so the caller takes an uncached path rather than
    keying a partial set.
    """
    root = Path(engine_root).resolve()
    scan_root = root / checker.SCAN_DIR
    if not scan_root.is_dir():
        return (str(root), ())
    entries = []
    for py in sorted(scan_root.rglob("*.py")):
        if py.name in checker.EXEMPT_FILES:
            continue
        try:
            st = py.stat()
        except OSError:
            return None
        entries.append((str(py), st.st_size, st.st_mtime_ns))
    return (str(root), tuple(entries))


def _embedded_path_violation_check(violations) -> Check:
    """Render the census result as the ``paths:embedded-assumptions`` Check."""
    if violations:
        shown = "; ".join(f"{rel}:{lineno} ({seg})" for rel, lineno, seg in violations[:5])
        more = f" (+{len(violations) - 5} more)" if len(violations) > 5 else ""
        return Check(
            name="paths:embedded-assumptions",
            status=WARN,
            detail=(
                f"{len(violations)} __file__-anchored .vnx-data/ROADMAP.yaml or "
                f"repo-root derivation(s) in scripts/lib — resolves the keystone, not "
                f"the project, in a central install. Route data/state through "
                f"vnx_paths.resolve_paths() and resolve the repo root CWD-first "
                f"(OI-1145): {shown}{more}"
            ),
        )
    return Check(
        name="paths:embedded-assumptions",
        status=PASS,
        detail=(
            "no __file__-anchored .vnx-data/ROADMAP.yaml or repo-root "
            "derivations in scripts/lib"
        ),
    )


def _check_embedded_path_assumptions() -> Check:
    """WARN on __file__-anchored .vnx-data/ROADMAP.yaml AND repo-root derivations.

    Central-mode-path-correctness (#1023/#1024) plus OI-1145: a bare
    ``Path(__file__)….parent…`` walk that builds a ``.vnx-data``/``ROADMAP.yaml``
    path, OR that resolves the REPO ROOT (``resolve_project_root(__file__)`` /
    a ``.git``-marker finder fed ``__file__``), resolves the KEYSTONE
    (``~/.vnx-system/versions/<v>/``) instead of the project in a central
    install. Delegates to the AST-based
    ``scripts/check_no_file_derived_data_paths.py`` detector — which carries a
    grandfathered allowlist for already-migrated last-resort fallbacks and traces
    module-level marker constants (e.g. ``_DEFAULT_RELATIVE_PATH = Path(".vnx-data/x")``
    joined against a file-anchored root elsewhere) — so this stays advisory-accurate
    with no false positives on doc literals or intentional defensive fallbacks.

    Scans the resolved engine root (VNX_HOME-equivalent: the central symlink
    target, the embedded project copy, or the dev checkout), NOT project_dir —
    ``scripts/lib`` is framework code, not project code, and only exists inside
    the engine tree.

    The result is memoized per process in ``_EMBEDDED_PATH_SCAN_CACHE``, keyed
    on the tree's file stats, so a second doctor run on an unchanged tree skips
    the 9-10 s AST sweep (test-suite-kosten TSK-2). ``scan_dir`` itself stays a
    pure function; ``clear_embedded_path_cache()`` forces a rescan.
    """
    try:
        engine_root = _engine.ensure_engine_on_path()
        import check_no_file_derived_data_paths as _checker
    except Exception as exc:
        return Check(
            name="paths:embedded-assumptions",
            status=WARN,
            detail=f"could not load central-mode path checker: {exc}",
        )

    cache_key = _embedded_path_scan_key(Path(engine_root), _checker)
    if cache_key is not None:
        cached = _EMBEDDED_PATH_SCAN_CACHE.get(cache_key)
        if cached is not None:
            return cached

    try:
        violations = _checker.scan_dir(engine_root)
    except Exception as exc:
        return Check(
            name="paths:embedded-assumptions",
            status=WARN,
            detail=f"central-mode path checker failed: {exc}",
        )

    result = _embedded_path_violation_check(violations)
    if cache_key is not None:
        _EMBEDDED_PATH_SCAN_CACHE[cache_key] = result
    return result


def _check_t0_state_freshness(project_dir: Path, data_root: Path) -> list[Check]:
    """Warn when t0_state.json is stale while sessions continued, or when the
    SessionStart refresh hook is missing (OI-1058).

    Renders the findings from the shared ``scripts/lib/t0_state_health`` module
    into this CLI's Check model, so the pip ``vnx doctor`` and the repo
    ``scripts/vnx_doctor.py`` surface agree on the message instead of drifting.
    """
    state_dir = data_root / "state"
    try:
        _engine.ensure_engine_on_path()
        from t0_state_health import assess_t0_state_health
    except Exception as exc:
        return [Check("t0_state", WARN, f"could not load t0_state_health module: {exc}")]

    assessment = assess_t0_state_health(state_dir, project_dir)
    if not assessment["exists"]:
        return []

    findings = assessment["findings"]
    if not findings:
        return [Check(
            "t0_state",
            PASS,
            f"t0_state.json is fresh ({assessment['age_human']}) and the refresh hook is wired",
        )]
    return [
        Check("t0_state", WARN, f"{f['message']} — {f['remediation']}")
        for f in findings
    ]


def _check_state_truth(project_dir: Path, data_root: Path) -> list[Check]:
    """ADR-134: the fields a T0 reads at its start against their source, the result of ``vnx state check``."""
    try:
        _engine.ensure_engine_on_path()
        from state_truth import doctor_row
        row = doctor_row(data_root / "state", project_dir)
    except Exception as exc:  # fail-closed: no measurement is a WARN, never a PASS and never a crash
        return [Check("state:truth", WARN, f"state truth: not measured ({type(exc).__name__})")]
    return [Check("state:truth", row[0].upper(), row[1])] if row else []


_DREAM_JOB_IDS = frozenset({
    "plist_missing", "plist_unreadable", "job_not_loaded", "arm_switch_off", "template_drift",
    "log_missing", "log_unreadable"})
_DREAM_REVIEW_IDS = frozenset({"reviews_unreadable", "review_overdue", "db_unavailable"})
# check name -> (finding ids it owns, sources it needs, sources that count once present).
# dream:liveness owns every other id, so a finding id this table does not know still lands on
# a check and is never dropped. `db` is only judged when the document carries it.
_DREAM_GROUPS = {
    "dream:job": (_DREAM_JOB_IDS, ("plist",), ("log",)),
    "dream:reviews": (_DREAM_REVIEW_IDS, ("reviews",), ("db",)),
}
_DREAM_NAMES = ("dream:liveness", "dream:job", "dream:reviews")


def _dream_unmeasured(reason: str) -> list[Check]:
    return [Check(name, WARN, f"unmeasured: {reason}") for name in _DREAM_NAMES]


def _dream_summary(name: str, doc: dict) -> str:
    if name == "dream:job":
        job = doc.get("job") or {}
        return (f"loaded={job.get('loaded')} last_exit={job.get('last_exit')} "
                f"arm_switch={job.get('arm_switch')} drift={job.get('drift')}")
    if name == "dream:reviews":
        rev = doc.get("reviews") or {}
        return (f"pending={rev.get('pending_count')} unreadable={rev.get('unreadable_count')} "
                f"oldest_age_seconds={rev.get('oldest_age_seconds')}")
    attempts = doc.get("attempts") or {}
    return f"state={doc.get('state')} attempt_age_hours={attempts.get('age_hours')}"


def _dream_check(name: str, doc: dict) -> Check:
    """One projection of the dream_liveness/1 document (ADR-066, doctor mapping).

    PASS only when this check's sources are all ``ok`` and none of its findings exists:
    a finding with ``measured: true`` is a measured deviation, one with ``measured: false``
    is an unmeasured source, and neither is ever a PASS.
    """
    owned, wanted, optional = _DREAM_GROUPS.get(name, (frozenset(), ("events",), ()))
    own = [f for f in doc.get("findings") or []
           if (f.get("id") in owned if name in _DREAM_GROUPS
               else f.get("id") not in _DREAM_JOB_IDS | _DREAM_REVIEW_IDS)]
    sources = doc.get("sources") or {}
    judged = wanted + tuple(key for key in optional if key in sources)
    bad = [f"{key}={sources.get(key, 'missing')}" for key in judged if sources.get(key) != "ok"]
    summary = _dream_summary(name, doc)
    if not own and not bad and (name in _DREAM_GROUPS or doc.get("state") == "ok"):
        return Check(name, PASS, summary)
    parts = [f"{f.get('id')}: {f.get('detail')}" for f in own]
    if bad:
        parts.append("unmeasured sources " + ", ".join(bad))
    return Check(name, WARN, f"{summary}; " + "; ".join(parts or [f"state={doc.get('state')}"]))


def _check_steering(data_root: Path) -> Check:
    """The steering report's consumer (ADR-072 decision 17): stale, absent or `error` is a WARN, never a FAIL."""
    try:
        _engine.ensure_engine_on_path()
        import operator_steering_dream
        fresh, message = operator_steering_dream.assess_report(data_root / "state")
    except Exception as exc:  # fail-closed: an unmeasurable report is a WARN, never a PASS and never a crash
        return Check("steering:report", WARN, f"unmeasured: {exc}")
    return Check("steering:report", PASS if fresh else WARN, message)


def _check_review_silence(project_dir: Path, data_root: Path) -> Check:
    """OI-3660: measured here, so an old ``t0_state.json`` does not matter; opens and closes no inbox point."""
    try:
        _engine.ensure_engine_on_path()
        import review_silence
        from datetime import datetime, timezone
        state = review_silence.measure(
            _engine.derive_project_id(project_dir), data_root / "state", now=datetime.now(timezone.utc))
        return Check("reviews:silence", PASS if state["status"] == "ok" else WARN, state["line"])
    except Exception as exc:  # fail-closed: an unmeasurable state is a WARN, never a PASS and never a crash
        return Check("reviews:silence", WARN, f"reviews: unmeasured ({type(exc).__name__}: {exc})")


def _alignment(result: dict) -> tuple[str, str]:
    """The status and the line for the JSON of ``vnx align check``. A KeyError or ValueError when it is no answer."""
    counts = {state: sum(folder.get(state, 0) for folder in result["folders"].values())
              for state in ("missing", "differs", "retired", "unmeasured")}
    code, found = result["exit_code"], {state: count for state, count in counts.items() if count}
    if result["schema"] != "align_check/1" or code != (2 if counts["unmeasured"] else 1 if found else 0) or not result["folders"]:
        raise ValueError("the counts and the exit code do not agree")
    if not found:
        return PASS, "alignment: equal"
    kinds = sorted({item["kind"] for item in result["items"] if item["state"] == "unmeasured"})
    parts = [f"{state} {count}" for state, count in found.items() if state != "unmeasured"]
    parts += [f"unmeasured ({', '.join(kinds)})"] if kinds else []
    if kinds == ["NoPin"] and len(parts) == 1:  # a project without a pin has no release to follow
        return PASS, f"alignment: {parts[0]}"
    return WARN, f"alignment: {', '.join(parts)}; `vnx align check` shows them"


def _check_alignment(project_dir: Path) -> Check:
    """ADR-125: the command itself in its own process, which writes no bytecode into the engine tree."""
    try:
        script = _engine.engine_root() / "scripts" / "align_cli.py"
        done = subprocess.run([sys.executable, str(script), "check", "--json", "--project-dir", str(project_dir)],
                              capture_output=True, text=True, timeout=60, check=False)
        result = json.loads(done.stdout)
        if done.returncode != result["exit_code"]:
            raise ValueError("another exit code than the answer")
        return Check("release:alignment", *_alignment(result))
    except Exception as exc:  # fail-closed: no answer is a WARN, never a PASS and never a crash; the text can hold a path
        return Check("release:alignment", WARN, f"alignment: unmeasured ({type(exc).__name__})")


def _check_setup_steps(project_dir: Path, data_root: Path) -> Check:
    """ADR-131 decision 5: the rows of ``vnx setup status``; no ledger is no open step, an unreadable one is a FAIL."""
    try:
        _engine.ensure_engine_on_path()
        import setup_steps
        rows = setup_steps.open_steps(
            data_root / "state", _engine.derive_project_id(project_dir), now=datetime.now(timezone.utc))
    except Exception as exc:  # fail-closed: a ledger that cannot be read is never "no open step"
        return Check("setup:steps", FAIL, f"the step ledger cannot be read ({type(exc).__name__}: {exc})")
    listed = "; ".join(f"{r.step} {r.state} ({r.reason or 'no cause known'}) since {r.since}" + (f": {r.command}" if r.command else "") for r in rows)
    return Check("setup:steps", WARN if rows else PASS, listed or "no setup step is open")


def _check_claude_login() -> Check:
    """OI-3664: when the claude logins end, measured here; a machine without claude has none."""
    if shutil.which("claude") is None:
        return Check("claude:login", PASS, "there is no claude here")
    try:
        _engine.ensure_engine_on_path()
        import login_notice
        from datetime import datetime, timezone
        state = login_notice.measure(now=datetime.now(timezone.utc))
        return Check("claude:login", PASS if state["status"] == "good" else WARN, state["line"],
                     {"good": "", "ending": "", "ended": "holds"}.get(state["status"], "unmeasured"))
    except Exception as exc:  # fail-closed: an unmeasurable login is a WARN, never a PASS and never a crash
        return Check("claude:login", WARN, f"logins: not measured ({type(exc).__name__})", "unmeasured")


def _check_dream(project_dir: Path) -> list[Check]:
    """The dream checks of ``vnx doctor``: one ``assess()`` call, three projections of it."""
    try:
        _engine.ensure_engine_on_path()
        import dream_liveness
    except Exception as exc:
        return _dream_unmeasured(f"dream_liveness module not loadable: {exc}")
    try:
        project_id = _engine.derive_project_id(project_dir)
        doc = dream_liveness.assess(dream_liveness.load_sources(project_id), project_id=project_id)
    except Exception as exc:  # fail-closed: an unreadable measurement is unmeasured, never a crash or a PASS
        return _dream_unmeasured(f"dream liveness could not be assessed: {exc}")
    return [_dream_check(name, doc) for name in _DREAM_NAMES]


def _check_optional_features(project_dir: Path, data_root: Path | None = None) -> list[Check]:
    """Fresh state, not evidence of an earlier merge or dispatch."""
    _engine.ensure_engine_on_path()
    import config_runtime
    import config_store_db
    import gate_profile
    import optional_features

    try:
        project_id = _engine.derive_project_id(project_dir)
        state_dir = (data_root if data_root is not None else _engine.resolve_data_root(project_dir)) / "state"
        store = state_dir / "runtime_coordination.db"
        if not store.exists() and not store.is_symlink():
            return [Check("optional_features", WARN, f"store_missing: {store} — run `vnx init`")]
        if config_runtime.autowire(state_dir, project_id) is not True:
            status = config_runtime.wire_status()
            raise optional_features.OptionalFeatureRefused("config_store_unreadable", f"{state_dir}: {status}")
        resolver = config_store_db.make_db_resolver(lambda _pid: state_dir, raise_on_error=True)
        # Check readability even when an override would bypass the DB layer.
        resolver(project_id, gate_profile.CI_GATE_KEY)
        taken = optional_features.snapshot(project_id, project_root=project_dir, resolver=resolver)
        rows = optional_features.waived_guarantees(project_id, snapshot=taken)
    except optional_features.OptionalFeatureRefused as exc:
        return [Check("optional_features", FAIL, f"OptionalFeatureRefused: {exc}")]
    except (OSError, sqlite3.Error) as exc:
        return [Check("optional_features", FAIL, f"config_store_unreadable: {exc}")]
    # Explicit, readable choices are informational; only refused state changes doctor health.
    checks = [Check("optional_features", PASS,
                    f"{r['feature']}: {r['key']}={r['value']} (source: {r['source']}); waived: {r['guarantee']}")
              for r in rows]
    if not rows:
        checks.append(Check("optional_features", PASS, "nothing waived"))
    if taken["ci"].conflict is not None:
        checks.append(Check("optional_features:ci", PASS, taken["ci"].conflict))
    return checks


def stage_checks(project_dir: Path, data_root: Path) -> list[Check]:
    """The checks that ``readiness.STAGE_CHECKS`` names, and no other."""
    return [*_check_tools(), _check_project_git(project_dir), *_check_directories(project_dir, data_root),
            _check_install_mode(project_dir), _check_state_root_location(data_root), _check_dual_install(project_dir),
            *_check_schema_versions(data_root), _check_skill_coverage(project_dir, data_root),
            *_check_worktree_roots(project_dir, data_root), _check_hook_paths(project_dir), _check_claude_login()]


def _print_report(project_dir: Path, data_root: Path, stages: tuple, checks: "list[Check]", optional: Check) -> None:
    import readiness

    for before, stage in zip((None, *stages), stages):
        print(f"  [{stage.state}]  {stage.name}  {readiness.sentence(stage, before)}".rstrip())
        if stage.state != readiness.REACHED and stage.missing:
            print(f"      missing: {', '.join(stage.missing)}")
            print(f"      next: {readiness.command(stage) or 'this version has no command for it yet'}")
    for name in readiness.shown_differences(project_dir, data_root):
        print(f"  shown.{name} in .vnx/project.yml is not what the configuration says; the configuration decides")
    print("  not offered:", ", ".join(f"{route.name} ({route.reason})" for route in readiness.routes(project_dir, data_root)))
    open_checks = [c for c in checks if c.status != PASS and any(
        fnmatchcase(c.name, name) for names in readiness.STAGE_CHECKS.values() for name in names)]
    for heading, shown in ("", open_checks), ("\n  for a maintainer", [c for c in checks if c not in open_checks]):
        print(heading)
        for c in shown:
            if c is optional:
                print("\n  current state")
            print(f"  [{c.status}]  {c.name:<28}  {c.detail}")


def vnx_doctor(args) -> int:
    project_dir = Path(args.project_dir).resolve()
    emit_json = getattr(args, "json", False)
    strict = getattr(args, "strict", False)

    # PR-PIP-2: resolve the runtime data root once (explicit > VNX_DATA_HOME >
    # existing ~/.vnx-data/<id> > existing project-local > fresh default) and
    # thread it through the runtime-tree checks so a clean (state-outside-project)
    # install validates against where state actually lives.
    data_root = _engine.resolve_data_root(project_dir)

    checks: list[Check] = []
    checks.extend([*_check_tools(), _check_project_git(project_dir)])
    checks.append(_check_claude_cli())
    checks.extend(_check_directories(project_dir, data_root))
    checks.append(_check_install_mode(project_dir))
    # Blocking: a release that is behind main is the fleet-release goal's defect.
    checks.append(_check_release_main_drift(project_dir))
    checks.append(_check_state_root_location(data_root))
    # Read-only: names a pre-#1437 XDG store that no resolver reads any more.
    legacy_project_id = _engine.derive_project_id(project_dir)
    checks.append(
        _check_legacy_store(legacy_project_id, _central_store_dir(legacy_project_id))
    )
    checks.append(_check_store_split(project_dir))
    checks.append(_check_dual_install(project_dir))
    checks.extend(_check_schema_versions(data_root))
    checks.append(_check_skill_coverage(project_dir, data_root, strict=strict))
    checks.append(_check_overrides(project_dir))
    checks.extend(_check_worktree_orphans(project_dir))
    checks.extend(_check_worktree_roots(project_dir, data_root))
    checks.append(_check_active_drain(data_root))
    checks.append(_check_hook_paths(project_dir))
    checks.append(_check_user_guard())
    checks.extend(_check_health_beacons(project_dir, data_root))
    checks.append(_check_cost_ledger_files(data_root))
    checks.append(_check_project_id_refusals(data_root))
    checks.extend(_check_launchd_agents(project_dir))
    checks.extend(_check_installed_plist_placeholders())
    checks.append(_check_embedded_path_assumptions())
    checks.extend(_check_t0_state_freshness(project_dir, data_root))
    checks.extend(_check_state_truth(project_dir, data_root))
    checks.extend(_check_dream(project_dir))
    checks.extend([_check_steering(data_root), _check_review_silence(project_dir, data_root), _check_alignment(project_dir), _check_claude_login()])
    checks.append(_check_setup_steps(project_dir, data_root))
    optional_checks = _check_optional_features(project_dir, data_root)
    checks.extend(optional_checks)

    _engine.ensure_engine_on_path()
    import readiness
    stages = readiness.stages(project_dir, data_root, checks, now=datetime.now(timezone.utc))

    passed = sum(1 for c in checks if c.status == PASS)
    warned = sum(1 for c in checks if c.status == WARN)
    failed = sum(1 for c in checks if c.status == FAIL)

    if emit_json:
        output = {
            "project_dir": str(project_dir),
            "strict": strict,
            "summary": {"pass": passed, "warn": warned, "fail": failed},
            "checks": [
                {"name": c.name, "status": c.status, "detail": c.detail}
                for c in checks
            ],
            "stages": [stage._asdict() for stage in stages],
        }
        print(json.dumps(output, indent=2))
    else:
        _print_report(project_dir, data_root, stages, checks, optional_checks[0])
        print()
        print(f"  Summary: {passed} passed, {warned} warned, {failed} failed")
        if strict and (warned > 0 or failed > 0):
            print("  [strict] non-zero warnings/failures → exit 1")

    if strict:
        return 1 if (failed > 0 or warned > 0) else 0
    return 1 if failed > 0 else 0
