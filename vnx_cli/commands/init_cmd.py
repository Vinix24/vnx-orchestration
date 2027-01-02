#!/usr/bin/env python3
"""vnx init — scaffold a new VNX project directory structure.

PR-PIP-2 (clean init footprint): the in-project tree is now tracked config
only — ``.vnx/config.yml``, a ``.vnx-project-id`` marker, and an optional
``agents/`` scaffold. The runtime state tree
(dispatches, receipts, logs, state) is created under the *resolved* state root
(a user-data-dir for pip installs), never inside the project map. This keeps
the committed footprint tiny (< 10 KB) and stops a pip-installed VNX from
writing runtime state into the package or the repo.

A-11 extension: adds .claude/ skeleton, local .vnx-data/ layout, .vnx-version
pin and root CLAUDE.md via Jinja2 templates (default/minimal). It writes no
plan file: the tracks DB is the plan source (ADR-047), so
``vnx horizon add ...`` is the first planning step, not a scaffolded document.
"""

import contextlib
import fcntl
import io
import json
import logging
import os
import plistlib
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from xml.parsers.expat import ExpatError

from vnx_cli import _engine, __version__, git_readiness

# Mirror of the char-class check in templates/vnx_shim.sh.tpl's pin validation
# (`[[ "$pin" =~ ^[A-Za-z0-9._-]+$ ]]`). Kept local to init_cmd because the
# pip-CLI engine resolver intentionally does NOT honor .vnx-version for engine
# selection (see _engine.engine_root). --set-version writes the pin file, but
# until design-track ``pip-cli-honor-pin-via-reexec`` lands the running pip CLI
# keeps using its own engine.
_VERSION_PIN_RE = re.compile(r"^[A-Za-z0-9._-]+$")

# P8 (gate-profiel-per-project): ``vnx init`` writes no profile file. The
# template it used to write carried ``gates:``/``extra:`` keys, while the only
# loader (scripts/lib/governance_profiles.py) reads ``required_gates:`` and
# ``scopes:`` — so the file told an operator that a setting existed where it
# did not. The profile is selected with ``VNX_GOVERNANCE_PROFILE``; this line is
# the whole delivery, and any file an operator already keeps is left alone.
GOVERNANCE_PROFILE_GUIDANCE = (
    "  governance profile: set VNX_GOVERNANCE_PROFILE to light, standard or heavy"
    " (standard = today's behaviour; the floor is documented in ADR-008)"
)

AGENTS_README = """\
# agents/

Place one subdirectory per agent here.

Each agent directory should contain:
- `CLAUDE.md`  — role-specific instructions for that terminal
- (optional) `skills/` — agent-local skill overrides

Example layout:
    agents/
      T1/CLAUDE.md
      T2/CLAUDE.md
      T3/CLAUDE.md
"""

CLAUDE_MD_TEMPLATE = """\
# Agent Instructions

## Role
Define the role for this agent terminal.

## Capabilities
List the tools and capabilities available.

## Workflow
1. Read the dispatch instruction
2. Implement changes
3. Write a completion report to the runtime reports directory

## Rules
- No TODO comments — complete all implementations
- Follow established project patterns
"""

# Runtime subdirs — created under the RESOLVED state root, not the project map.
VNX_DATA_SUBDIRS = [
    "dispatches/pending",
    "dispatches/active",
    "dispatches/completed",
    "dispatches/rejected",
    "dispatches/failed",
    "receipts",
    "unified_reports",
    "logs",
    "state",
    "pids",
    "locks",
]

# Local .vnx-data/ subdirs written by the init scaffold (always project-local).
VNX_DATA_INIT_SUBDIRS = [
    "state",
    "dispatches/pending",
    "dispatches/active",
    "dispatches/completed",
    "events",
    "unified_reports",
]

_VALID_TEMPLATES = {"default", "minimal"}

# ---------------------------------------------------------------------------
# D5a — attestation trust-root scaffold content
# ---------------------------------------------------------------------------

_ATTEST_ALLOWED_SIGNERS_SCAFFOLD = """\
# VNX attestation trust-root — provisioned by vnx init.
#
# This file lists the SSH public keys that the attestation gate trusts.
# An empty file means NO signatures are accepted — the gate will warn on every
# PR until at least one key is added here.
#
# Format (SSH allowed_signers):
#   <identity> <keytype> <base64-pubkey>
#
# Example:
#   operator@your-repo ssh-ed25519 AAAA...
#
# Operator provisioning step: see docs/governance/KEY_PROVISIONING.md
#   1. Generate a signing key (ssh-keygen -t ed25519)
#   2. Append: <email> <keytype> <pubkey-contents>
#   3. Run: git config gpg.ssh.allowedSignersFile .vnx-attest/allowed_signers
#
# NEVER commit the private key.  This file contains PUBLIC keys only.
"""

_ATTEST_README_CONTENT = """\
# .vnx-attest/

Attestation trust-root for the VNX governance gate.

## Files

- `allowed_signers` — SSH public keys trusted by the attestation gate.
  Provisioned by `vnx init`.  Populated by the operator key-provisioning step.
- `governed.ndjson` — Hash-chained ledger of governed attestation records.
  Written by the signing step at governed build time.
- `adhoc.ndjson` — Ledger of ad-hoc (ungoverned) attestation records.

## Operator provisioning

Before the attestation gate can accept any PR, complete the key-provisioning
step described in:

  docs/governance/KEY_PROVISIONING.md

The private key is NEVER committed here.  This directory contains PUBLIC
keys (in `allowed_signers`) and ledger records only.

## CODEOWNERS protection

`allowed_signers` and the gate workflow (`.github/workflows/attestation-gate.yml`)
are CODEOWNERS-protected — any change requires a maintainer review.  This
prevents a PR from self-authorizing a new signing key.
"""

# Sentinel line used for idempotency detection in CODEOWNERS.
_CODEOWNERS_ATTEST_SENTINEL = ".vnx-attest/allowed_signers"

_CODEOWNERS_ATTEST_BLOCK = """\

# VNX attestation trust-root — provisioned by vnx init.
# Replace @your-github-handle with your actual GitHub username.
.vnx-attest/allowed_signers @your-github-handle
.github/workflows/attestation-gate.yml @your-github-handle
.vnx/governance_enforcement.yaml @your-github-handle
"""


def _assert_symlink_safe(path: Path, root: Path) -> None:
    """Refuse scaffold writes that would escape the project root via symlinks.

    Raises OSError (fail loud, naming the offending component) when:
      - ``path`` is not lexically under ``root``;
      - ``path`` itself is an existing symlink (never follow/replace-through);
      - any parent directory component between ``root`` and ``path`` is a
        symlink whose target resolves OUTSIDE ``root``.

    A symlink component that resolves back INSIDE the project root is allowed
    (e.g. an operator linking .vnx-data to a sibling dir inside the project).
    """
    root_resolved = Path(root).resolve()
    path = Path(path)
    try:
        rel = path.relative_to(root_resolved)
    except ValueError:
        raise OSError(
            f"refusing to scaffold {path}: outside project root {root_resolved}"
        ) from None
    if path.is_symlink():
        raise OSError(
            f"refusing to write {path}: target is an existing symlink "
            f"(-> {os.readlink(path)})"
        )
    current = root_resolved
    for part in rel.parts[:-1]:
        current = current / part
        if current.is_symlink():
            resolved = current.resolve()
            if not _is_within(resolved, root_resolved):
                raise OSError(
                    f"refusing to write {path}: parent component {current} is a "
                    f"symlink escaping the project root (-> {resolved})"
                )


def _atomic_write(path: Path, content: str, root: Path) -> None:
    """Write ``content`` to ``path`` via a tmp file + os.replace (atomic).

    Symlink-safe: ``root`` is the project root being initialised; the write is
    refused (OSError) if ``path`` or any parent component up to ``root`` is a
    symlink escaping that root — the scaffold never lands outside the project.

    Uses a randomized temp name in the same directory so a pre-planted symlink
    at a fixed ``.tmp`` path cannot be followed/truncated (symlink-TOCTOU).
    """
    _assert_symlink_safe(path, root)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Post-mkdir re-check: closes the window where a component was swapped for
    # an escaping symlink between the pre-check and the directory creation.
    if not _is_within(path.parent, root):
        raise OSError(
            f"refusing to write {path}: resolved parent {path.parent.resolve()} "
            f"escapes project root {Path(root).resolve()}"
        )
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _write_project_id_marker(project_dir: Path, project_id: str) -> bool:
    """Write/refresh ``.vnx-project-id`` first line to ``project_id``.

    Preserves any orchestrator/agent ids already on lines 2-3. Returns True if
    the file was created/changed, False if it already carried this id.
    """
    marker = project_dir / _engine.PROJECT_FILE_NAME
    existing_lines: list[str] = []
    if marker.is_file():
        try:
            existing_lines = marker.read_text(encoding="utf-8").splitlines()
        except OSError:
            existing_lines = []
    if existing_lines and existing_lines[0].strip() == project_id:
        return False
    rest = existing_lines[1:] if len(existing_lines) > 1 else []
    _atomic_write(marker, "\n".join([project_id, *rest]) + "\n", project_dir)
    return True


def _anchor_tenant_marker(data_root: Path, project_id: str) -> None:
    """Write ``<data_root>/.vnx-project-id`` when absent; never overwrite one.

    The migration runners resolve the tenant fail-closed from the DB path, the
    nearest ``.vnx-project-id`` walking up from the DB, or VNX_PROJECT_ID
    (ADR-007). A data root outside the ``.vnx-data/<pid>`` layout and outside
    the project tree has none of the three, so the marker anchors THIS store's
    tenant on disk instead of through a process-wide env mutation that would
    leak across a fleet sweep or a shared test process.
    """
    marker = data_root / _engine.PROJECT_FILE_NAME
    if marker.exists():
        return
    try:
        marker.write_text(project_id + "\n", encoding="utf-8")
    except OSError:
        pass  # vnx-silent-except: advisory — central stores still resolve via the DB-path anchor


def _is_within(child: Path, parent: Path) -> bool:
    try:
        Path(child).resolve().relative_to(Path(parent).resolve())
        return True
    except ValueError:
        return False


def _templates_root(template: str) -> Path:
    """Return the path to the init template set (default or minimal)."""
    return _engine.engine_root() / "templates" / "init" / template


def _render_template(tmpl_path: Path, ctx: dict) -> str:
    """Render a Jinja2 .j2 template file with ``ctx`` as the template context."""
    from jinja2 import Environment, FileSystemLoader, StrictUndefined
    env = Environment(
        loader=FileSystemLoader(str(tmpl_path.parent)),
        undefined=StrictUndefined,
        keep_trailing_newline=True,
    )
    return env.get_template(tmpl_path.name).render(**ctx)


def _assert_engine_root_renderable(engine_root: str) -> None:
    """Refuse an engine root that cannot sit inside a hook command (OI-2117 item e).

    ``settings.json.j2`` puts ``engine_root`` into shell source inside double quotes. A quote, a
    ``$(`` or a backtick in the path would end the string or run code, so the value is rendered
    through ``t0_subagent_block.registered_command``, which accepts only the allowlist
    ``hook_coverage.registered_command`` applies to a VNX home; its ValueError names the value.
    A test pins the template's literal command to that function's output.
    """
    _engine.ensure_engine_on_path()
    import t0_subagent_block

    t0_subagent_block.registered_command(engine_root)


def _print_missing_guard_notice() -> None:
    """One line when no account has the user-level T0 guard (the templates do not register it)."""
    _engine.ensure_engine_on_path()
    import guard_install

    notice = guard_install.missing_guard_notice(guard_install.home_dir())
    if notice:
        print(f"  {notice}")


def _scaffold_claude_dir(project_dir: Path, tmpl_root: Path, ctx: dict, force: bool) -> None:
    """Create the .claude/ skeleton from templates."""
    claude_dir = project_dir / ".claude"

    t0_md = claude_dir / "terminals" / "T0" / "CLAUDE.md"
    t0_md.parent.mkdir(parents=True, exist_ok=True)
    if not t0_md.exists() or force:
        _atomic_write(t0_md, _render_template(tmpl_root / "terminals" / "T0_claude_md.j2", ctx), project_dir)
        print(f"  created {t0_md.relative_to(project_dir)}")
    else:
        print(f"  exists  {t0_md.relative_to(project_dir)}")

    skills_dir = claude_dir / "skills"
    if not skills_dir.exists():
        skills_dir.mkdir(parents=True, exist_ok=True)
        print(f"  created {skills_dir.relative_to(project_dir)}/")
    else:
        print(f"  exists  {skills_dir.relative_to(project_dir)}/")

    settings_path = claude_dir / "settings.json"
    # settings.json is project-owned (custom env, permissions, hooks): scaffolded
    # only when absent, ALWAYS preserved under --force — the same contract as the
    # .vnx-version pin (OI-695). Operators refresh the VNX-owned keys via
    # `vnx regen-settings --merge`, not by clobbering the project file.
    if not settings_path.exists():
        _assert_engine_root_renderable(ctx["engine_root"])
        _atomic_write(settings_path, _render_template(tmpl_root / "settings.json.j2", ctx), project_dir)
        print(f"  created {settings_path.relative_to(project_dir)}")
        _print_missing_guard_notice()
    else:
        print(f"  exists  {settings_path.relative_to(project_dir)}")


def _scaffold_vnx_data_local(project_dir: Path) -> None:
    """Create the project-local .vnx-data/ skeleton."""
    vnx_data = project_dir / ".vnx-data"
    for subdir in VNX_DATA_INIT_SUBDIRS:
        (vnx_data / subdir).mkdir(parents=True, exist_ok=True)
    print(f"  created .vnx-data/ (local scaffold)")


def _write_vnx_version(project_dir: Path, version: str, set_version: str | None = None) -> str:
    """Write/preserve .vnx-version in ``project_dir``. Returns the action taken.

    The pin is operator-owned state, not a scaffold artifact: an existing pin
    is ALWAYS preserved, even under ``--force`` — ``--force`` refreshes
    scaffold files, it must never silently reset a pin back to the running
    package version (that was the direct cause of the fleet version-pin
    drift this function fixes). The only way to rewrite an existing pin is
    the explicit ``set_version`` argument (``vnx init --set-version <ver>``).

    Returns one of "preserved", "set", "created".
    """
    path = project_dir / ".vnx-version"
    existed = path.is_file()
    if set_version:
        _atomic_write(path, set_version + "\n", project_dir)
        return "set" if existed else "created"
    if existed:
        return "preserved"
    _atomic_write(path, version + "\n", project_dir)
    return "created"


def _write_root_claude_md(project_dir: Path, tmpl_root: Path, ctx: dict, force: bool) -> None:
    path = project_dir / "CLAUDE.md"
    if path.exists() and not force:
        print("  exists  CLAUDE.md")
        return
    _atomic_write(path, _render_template(tmpl_root / "claude_md.j2", ctx), project_dir)
    print("  created CLAUDE.md")


def _update_gitignore(project_dir: Path) -> None:
    """Append .vnx-data/ to .gitignore if not already present."""
    gi_path = project_dir / ".gitignore"
    marker = ".vnx-data/"
    if gi_path.exists():
        content = gi_path.read_text(encoding="utf-8")
        if marker in content:
            print(f"  exists  .gitignore (already has {marker})")
            return
        new_content = content.rstrip() + "\n\n# VNX runtime state\n" + marker + "\n"
    else:
        new_content = "# VNX runtime state\n" + marker + "\n"
    _atomic_write(gi_path, new_content, project_dir)
    print(f"  updated .gitignore (added {marker})")


def _emit_bootstrap_event(data_root: Path, status: str, error: str = "") -> None:
    """Append an audit event to data_root/events/db_bootstrap.ndjson (ADR-005)."""
    import fcntl
    import json
    from datetime import datetime, timezone

    events_dir = data_root / "events"
    events_dir.mkdir(parents=True, exist_ok=True)
    log_path = events_dir / "db_bootstrap.ndjson"
    record: dict = {
        "event_type": "db_bootstrap",
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "status": status,
    }
    if error:
        record["error"] = error
    line = json.dumps(record, separators=(",", ":")) + "\n"
    with open(log_path, "a", encoding="utf-8") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        f.write(line)


def _seed_default_pool_config(db_path: Path, project_id: str) -> None:
    """Seed default pool_config + worker_pools rows for project_id. Idempotent.

    ADR-007: UNIQUE(project_id, pool_id) is the natural guard.  Migration 0020
    seeds a ('vnx-dev', 'default') row; this function upgrades that legacy row
    to ``project_id`` instead of inserting a second row.  This prevents the W1
    Phase-2 vnx-dev->pid restamp from colliding on the composite UNIQUE.

    pool_config must be updated/inserted before worker_pools (FK dependency).
    """
    import sqlite3 as _sqlite3
    conn = _sqlite3.connect(str(db_path), timeout=10.0)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        # FKs are suspended during the seed upgrade: migration 0020 creates a
        # (pool_config='vnx-dev', worker_pools='vnx-dev') pair linked by FK.  When
        # we upgrade both rows to project_id we must avoid a transient FK violation
        # between the two UPDATEs.  The final state is consistent, so re-enabling
        # FKs after COMMIT is safe.
        conn.execute("PRAGMA foreign_keys = OFF")

        # pool_config: ensure exactly one default row for project_id.
        existing = conn.execute(
            "SELECT project_id FROM pool_config WHERE pool_id = ?",
            ("default",),
        ).fetchone()
        if existing is None:
            conn.execute(
                """
                INSERT INTO pool_config
                    (project_id, pool_id, min_workers, max_workers, target_workers,
                     role_mix_json, provider_mix_json, scale_policy, cooldown_seconds)
                VALUES (?, 'default', 0, 4, 1,
                        '["backend-developer"]',
                        '["claude"]',
                        'queue_depth_v1', 120)
                """,
                (project_id,),
            )
        elif existing[0] == "vnx-dev" and project_id != "vnx-dev":
            conn.execute(
                "UPDATE pool_config SET project_id = ? WHERE pool_id = ? AND project_id = ?",
                (project_id, "default", "vnx-dev"),
            )
        # else: already seeded for project_id (or vnx-dev -> vnx-dev); leave untouched.

        # worker_pools: mirror the same idempotent upgrade so the FK target and
        # the runtime state row stay one-to-one with pool_config.
        existing_wp = conn.execute(
            "SELECT project_id FROM worker_pools WHERE pool_id = ?",
            ("default",),
        ).fetchone()
        if existing_wp is None:
            conn.execute(
                """
                INSERT INTO worker_pools
                    (project_id, pool_id, state, current_size, target_size)
                VALUES (?, 'default', 'idle', 0, 0)
                """,
                (project_id,),
            )
        elif existing_wp[0] == "vnx-dev" and project_id != "vnx-dev":
            conn.execute(
                "UPDATE worker_pools SET project_id = ? WHERE pool_id = ? AND project_id = ?",
                (project_id, "default", "vnx-dev"),
            )

        conn.commit()
        # Re-enable FK enforcement now the consistent (project_id, default) pair
        # is in place.
        conn.execute("PRAGMA foreign_keys = ON")
    finally:
        conn.close()


def _bootstrap_runtime_dbs(data_root: Path, project_id: str | None = None) -> None:
    """Bootstrap runtime_coordination.db and quality_intelligence.db. Idempotent.

    Runs after vnx init creates the directory scaffold. Applies the full
    migration chain (v1-v10 base schema + project_id columns + every numbered
    migration auto_apply handles, through 0033) so that vnx track list, vnx pool
    status, and vnx dream status return empty results instead of "no such table".

    Step order matters:
      1. init_schema: applies base schema v1 through v10 (dispatches table
         created WITHOUT project_id — CREATE TABLE IF NOT EXISTS is a no-op).
      2. run_runtime_coordination_migration: idempotently adds project_id column
         to dispatches, terminal_leases, etc. (migration 0010). This must run
         BEFORE auto_apply so that migration 0022 (which SELECTs project_id from
         the old dispatches table) does not fail with "no such column: project_id".
      3. auto_apply: applies numbered migrations 0015+ (project_id on the cold
         tables, tracks, pool, dispatches rebuild with CHECK, dispatch claim,
         horizon, the 0031 tenant/FK repair). 0031 resolves the tenant fail-closed,
         so when project_id is given the tenant marker is anchored in data_root
         first (``_anchor_tenant_marker``).

    When project_id is provided, inserts a default pool_config + worker_pools row
    for that project so vnx pool status works immediately after migrate.

    Raises RuntimeError (or the original exception) if any core step fails.
    An attempted quality_intelligence.db bootstrap must also succeed.
    """
    print()
    print("Bootstrapping runtime databases...")

    state_dir = data_root / "state"
    state_dir.mkdir(parents=True, exist_ok=True)

    # runtime_coordination.db — CORE: must succeed, any failure raises.
    from coordination_db import init_schema, db_path_from_state_dir  # type: ignore
    init_schema(state_dir)
    db_path = db_path_from_state_dir(state_dir)

    # Step 2: add project_id columns (migration 0010) before numbered runners.
    # init_schema v1-v10 creates dispatches via CREATE TABLE IF NOT EXISTS, so
    # the column is absent on a fresh DB. run_runtime_coordination_migration
    # adds it idempotently; auto_apply 0022 then safely SELECTs project_id.
    from project_id_migration import run_runtime_coordination_migration  # type: ignore
    if project_id:
        _anchor_tenant_marker(data_root, project_id)
    run_runtime_coordination_migration(db_path)

    # Step 3: numbered migrations 0015+ — CORE. The 0031 tenant/FK repair refuses
    # to guess a tenant, so anchor it on disk before the walk reaches it.
    from migrations.auto_apply import auto_apply  # type: ignore
    auto_apply(db_path)

    # Safety: ensure runtime_schema_version table exists and has at least version 10
    # stamped. The migration chain creates and stamps it, but if init_schema ran
    # against a packaged wheel where the schema SQL path resolves differently, the
    # table may be absent — CREATE TABLE IF NOT EXISTS ensures the INSERT OR IGNORE
    # below never hits "no such table: runtime_schema_version" (swallowed in caller).
    import sqlite3 as _sqlite3
    with _sqlite3.connect(str(db_path)) as _conn:
        _conn.execute(
            "CREATE TABLE IF NOT EXISTS runtime_schema_version ("
            "version INTEGER PRIMARY KEY, "
            "applied_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')), "
            "description TEXT NOT NULL)"
        )
        _conn.execute(
            "INSERT OR IGNORE INTO runtime_schema_version (version, description) "
            "VALUES (10, 'runtime_coordination bootstrap')"
        )

    # Seed default pool_config + worker_pools row for this project so that
    # vnx pool status works immediately after vnx init / vnx migrate.
    if project_id:
        _seed_default_pool_config(db_path, project_id)

    print("  bootstrapped runtime_coordination.db")

    # ADR-005: emit ledger event so bootstrap is auditable.
    try:
        _emit_bootstrap_event(data_root, status="success")
    except Exception:
        pass  # advisory — never block bootstrap for an audit event

    # quality_intelligence.db — refuse an unsuccessful tenant bootstrap.
    try:
        engine_root = _engine.engine_root()
        schema_file = engine_root / "schemas" / "quality_intelligence.sql"
        if schema_file.exists():
            import contextlib
            import io
            from quality_db_init import bootstrap_qi_db  # type: ignore
            qi_db = state_dir / "quality_intelligence.db"
            with contextlib.redirect_stdout(io.StringIO()) as output:
                if not bootstrap_qi_db(qi_db, schema_file):
                    raise RuntimeError(output.getvalue())
            print("  bootstrapped quality_intelligence.db")
        else:
            print("  skipped quality_intelligence.db (schema file not found)", file=sys.stderr)
    except Exception as exc:
        raise RuntimeError(f"quality_intelligence.db bootstrap failed: {exc}") from exc


def _provision_attest_trust_root(project_dir: Path, force: bool) -> None:
    """Create .vnx-attest/ scaffold + idempotently add CODEOWNERS trust-root entries.

    D5a: provisions the structure (allowed_signers scaffold + README).
    NEVER generates a signing key — that is an operator Touch-ID step.
    """
    attest_dir = project_dir / ".vnx-attest"
    attest_dir.mkdir(parents=True, exist_ok=True)

    signers_path = attest_dir / "allowed_signers"
    if not signers_path.exists() or force:
        _atomic_write(signers_path, _ATTEST_ALLOWED_SIGNERS_SCAFFOLD, project_dir)
        print(f"  created .vnx-attest/allowed_signers (scaffold — no key generated)")
    else:
        print(f"  exists  .vnx-attest/allowed_signers")

    readme_path = attest_dir / "README.md"
    if not readme_path.exists() or force:
        _atomic_write(readme_path, _ATTEST_README_CONTENT, project_dir)
        print(f"  created .vnx-attest/README.md")
    else:
        print(f"  exists  .vnx-attest/README.md")

    # CODEOWNERS — idempotent: append only when the sentinel line is absent.
    codeowners_path = project_dir / "CODEOWNERS"
    existing = ""
    if codeowners_path.exists():
        try:
            existing = codeowners_path.read_text(encoding="utf-8")
        except OSError:
            existing = ""

    if _CODEOWNERS_ATTEST_SENTINEL in existing:
        print(f"  exists  CODEOWNERS (attest entries already present)")
    else:
        new_content = existing.rstrip() + _CODEOWNERS_ATTEST_BLOCK
        _atomic_write(codeowners_path, new_content, project_dir)
        print(f"  {'updated' if existing else 'created'} CODEOWNERS (added attest trust-root entries)")


def _provision_github_workflow(project_dir: Path) -> None:
    """Copy attestation-gate.yml from the engine template into .github/workflows/.

    D5b: idempotent — skips if the file already exists.  Never clobbers an
    existing workflow.  If the template is absent (non-standard install), warns
    and skips so the rest of init is not affected.
    """
    # Template is shipped in the engine's templates/init/ tree.
    template_path = _engine.engine_root() / "templates" / "init" / "attestation-gate.yml"
    if not template_path.exists():
        print(
            "  skipped .github/workflows/attestation-gate.yml "
            "(template not found in engine root — provision manually)",
            file=sys.stderr,
        )
        return

    dest = project_dir / ".github" / "workflows" / "attestation-gate.yml"
    if dest.exists():
        print(f"  exists  .github/workflows/attestation-gate.yml")
        return

    dest.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(dest, template_path.read_text(encoding="utf-8"), project_dir)
    print(f"  created .github/workflows/attestation-gate.yml")


def _claim_identity(project_dir: Path, option: str | None) -> str:
    """The same choice as the source entry (scripts/lib/init_identity.py)."""
    _engine.ensure_engine_on_path()
    from init_identity import claim_init_identity, holds_own_store

    claim_store = os.environ.get("VNX_DATA_DIR_EXPLICIT") != "1" and not holds_own_store(project_dir)
    project_dir.mkdir(parents=True, exist_ok=True)
    return claim_init_identity(
        project_dir, option or os.environ.get("VNX_PROJECT_ID") or None,
        claim_store=claim_store, write_marker=_write_project_id_marker,
    )


def _write_contract(project_dir: Path) -> bool:
    """``.vnx/project.yml`` with empty values, once; an existing one stays, also with ``--force`` (ADR-131 decision 2)."""
    _engine.ensure_engine_on_path()
    import project_contract
    try:
        written = project_contract.write_new(project_dir, {})
    except project_contract.ContractRefused as exc:
        raise OSError(str(exc)) from None
    print(f"  {'created' if written else 'exists '} {project_contract.FILE}" + (" (fill it in)" if written else ""))
    return written


@contextlib.contextmanager
def _quiet_tables():
    """Holds back what the bootstrap says, and the warning that an index waits for its table; a failure shows it all."""
    log, said, held = logging.getLogger("coordination_db"), io.StringIO(), []
    waits = ("table does not exist", "missing column(s): %s")
    through = lambda record: not str(record.msg).endswith(waits) or held.append(record) is not None  # noqa: E731
    log.addFilter(through)
    try:
        with contextlib.redirect_stdout(said):
            yield
    except Exception:
        print(said.getvalue(), *(record.getMessage() for record in held), sep="\n", file=sys.stderr)
        raise
    finally:
        log.removeFilter(through)


def vnx_init(args) -> int:
    raw_dir = getattr(args, "project_path", None) or args.project_dir
    project_dir = Path(raw_dir).resolve()
    template = getattr(args, "template", "default") or "default"
    force = getattr(args, "force", False)
    set_version = getattr(args, "set_version", None)

    if template not in _VALID_TEMPLATES:
        print(f"  error: unknown template {template!r}. Choose: {', '.join(sorted(_VALID_TEMPLATES))}", file=sys.stderr)
        return 1

    if set_version and not _VERSION_PIN_RE.match(set_version):
        print(
            f"  error: --set-version {set_version!r} invalid: must match {_VERSION_PIN_RE.pattern}",
            file=sys.stderr,
        )
        return 1

    print(f"Initialising VNX project at: {project_dir}")
    print(f"  template: {template}")

    # Safety gate: abort if already initialised and --force not set.
    version_pin = project_dir / ".vnx-version"
    if version_pin.exists() and not force and not set_version:
        try:
            if _write_contract(project_dir):
                print("\nThis project was already initialised: only the contract is added.")
                return 0
        except OSError as exc:
            print(f"\n  error: scaffold write refused: {exc}", file=sys.stderr)
            return 1
    if version_pin.exists() and not force:
        print(
            f"\n  error: .vnx-version already exists ({version_pin.read_text().strip()}).\n"
            "  Use --force to reinitialise (keeps the current pin), or\n"
            "  --force --set-version <ver> to repin.",
            file=sys.stderr,
        )
        return 1

    try:
        project_id = _claim_identity(project_dir, getattr(args, "project_id", None))
    except (OSError, ValueError) as exc:
        print(f"  error: {exc}", file=sys.stderr)
        return 1

    # Every scaffold write below goes through the symlink-safe _atomic_write;
    # a refusal (hostile/escaping symlink in the target tree) aborts init with
    # a clear error instead of writing outside the project root.
    try:
        rc = _vnx_init_scaffold(
            project_dir, template, force, set_version, project_id
        )
        _print_store_split(project_dir)
        return rc
    except (OSError, RuntimeError) as exc:
        print(f"\n  error: scaffold write refused: {exc}", file=sys.stderr)
        return 1


def _print_store_split(project_dir: Path) -> None:
    """The ``store:split`` line of doctor, once; init moves nothing (OI-3843)."""
    _engine.ensure_engine_on_path()
    from store_split_row import check_store_split

    status, detail = check_store_split(project_dir)
    if status != "PASS":
        print(f"  {status} store:split: {detail}")


def _install_root_refused(engine_root: Path, plist_name: str) -> bool:
    """OI-1117 / OI-1942: refuse an engine root that is not stable.

    The engine root becomes VNX_HOME in the plist. A root that is not stable
    (ephemeral worktree, linked worktree, unregistered clone) leaves a job that
    points at a path that disappears and replaces the operator's job of the
    same Label. Prints the reason and the manual command; returns True when
    the install must be skipped.
    """
    _engine.ensure_engine_on_path()
    from launchd_install_guard import refusal_reason
    refused = refusal_reason(engine_root)
    if refused is None:
        return False
    print(
        f"  skipped {plist_name} launchd agent: {refused}. "
        "Install from the main checkout or a central install: "
        f"bash scripts/launchd/reload_plist.sh {plist_name}"
    )
    return True


def _render_plist_template(
    content: str, plist_name: str, vnx_home: str, project_id: str, project_root: str
) -> str:
    """OI-1942: substitute placeholders, failing closed.

    A per-project template installed with an empty or malformed id, or with any
    placeholder left over, would land a job that runs against the wrong store
    (the measured literal `${VNX_PROJECT_ID}` survived for five weeks). Mirrors
    reload_plist.sh's checks. Raises RuntimeError on either condition.
    """
    if "${VNX_PROJECT_ID}" in content and not _engine._PROJECT_ID_RE.match(project_id or ""):
        raise RuntimeError(
            f"{plist_name} is a per-project template but project id {project_id!r} does not "
            f"match {_engine._PROJECT_ID_RE.pattern}: refusing to install"
        )
    content = content.replace("${VNX_HOME}", vnx_home)
    content = content.replace("${VNX_PROJECT_ID}", project_id)
    content = content.replace("${VNX_PROJECT_ROOT}", project_root)

    leftover = sorted(set(re.findall(r"\$\{[A-Za-z_][A-Za-z0-9_]*\}", content)))
    if leftover:
        raise RuntimeError(
            f"unresolved placeholder(s) remain in {plist_name}.plist after substitution: "
            f"{', '.join(leftover)}: refusing to install"
        )
    return content


def _install_launchd_agent(
    vnx_home: str, plist_name: str, project_id: str = "", project_root: str = ""
) -> bool:
    """Install a VNX launchd plist by name (OI-917, generalized for OI-1409).

    Reads the plist template from the engine root's scripts/launchd/ directory,
    substitutes ``${VNX_HOME}`` with the resolved VNX home path,
    ``${VNX_PROJECT_ID}`` with the project's id (OI-1253 fix-forward: a job
    identifies its project via VNX_PROJECT_ID, one instance per project, never
    via a hardcoded store path), and ``${VNX_PROJECT_ROOT}`` with the project's
    checkout path (OI-1629 deel c: a job that sweeps per-project worktrees must
    be pointed at the PROJECT's checkout, not at the shared engine root — see
    _install_cleanup_reviewed_worktrees_runner), writes atomically to
    ``~/Library/LaunchAgents/``, and loads via launchctl.

    OI-1510 (golf C, C3): the destination filename is derived from the
    template's own RESOLVED Label, never from the ``plist_name`` argument.
    Mirrors ``reload_plist.sh``'s identical fix for the manual-install path
    (see that script's OI-1509/OI-1510 comment) — before this, every
    project's ``vnx init`` landed at the same
    ``~/Library/LaunchAgents/<plist_name>.plist`` regardless of what a
    per-project template's Label actually resolved to, so a second project
    installing the same template silently unloaded and overwrote the first
    project's job file.

    Returns True if the plist was installed or reloaded.
    Returns False if the template does not exist (not a VNX orchestration repo
    or central install — silently skip), or if the install guard refuses the
    engine root (OI-1942: ``scripts/lib/launchd_install_guard.py``; the reason
    is printed).

    Raises RuntimeError if launchctl load fails, if the resolved plist has
    no readable Label, if a per-project template gets an invalid project id,
    or if any ``${...}`` placeholder remains after substitution (never silent).
    Raises OSError if the template exists but is unreadable.
    """
    # --- OI-1117 / OI-1942: one install guard, shared with reload_plist.sh ----
    engine_root = _engine.engine_root().resolve()
    if _install_root_refused(engine_root, plist_name):
        return False

    template = engine_root / "scripts" / "launchd" / f"{plist_name}.plist"
    if not template.is_file():
        return False

    # --- OI-1117: test-isolation guard — refuse write to host LaunchAgents ---
    # vnx_paths is importable because _engine.resolve_data_root() already
    # called ensure_engine_on_path() during _vnx_init_scaffold.
    from vnx_paths import refuse_real_launch_agents_write_under_test_runner
    dest_dir = Path.home() / "Library" / "LaunchAgents"
    refuse_real_launch_agents_write_under_test_runner(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)

    content = _render_plist_template(
        template.read_text(encoding="utf-8"), plist_name, vnx_home, project_id, project_root
    )

    # OI-1510: destination filename comes from the RESOLVED Label, not the
    # plist_name argument — see the docstring above.
    try:
        resolved_label = plistlib.loads(content.encode("utf-8")).get("Label")
    except (plistlib.InvalidFileException, ExpatError, ValueError):
        resolved_label = None
    if not isinstance(resolved_label, str) or not resolved_label:
        raise RuntimeError(
            f"could not read a Label out of {plist_name}.plist after "
            "${VNX_HOME}/${VNX_PROJECT_ID}/${VNX_PROJECT_ROOT} substitution — "
            "refusing to install under an unresolvable destination filename "
            "(OI-1510)"
        )
    dest = dest_dir / f"{resolved_label}.plist"

    fd, tmp_name = tempfile.mkstemp(dir=str(dest_dir), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp_name, str(dest))
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise

    # OI-1891: the plist write guard above protects the file, not the launchd
    # domain. Refuse before the first mutating verb unless launchctl is the
    # conftest shim.
    from vnx_paths import refuse_real_launchctl_under_test_runner
    refuse_real_launchctl_under_test_runner()

    # Idempotent: unload any previously loaded instance before reloading.
    subprocess.run(
        ["launchctl", "unload", str(dest)], capture_output=True,
    )
    result = subprocess.run(
        ["launchctl", "load", "-w", str(dest)],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"launchctl load failed for {plist_name}: "
            f"{result.stderr.strip() or result.stdout.strip()}"
        )

    # Verify the agent is registered. Exact match on the label field (last
    # whitespace-delimited token of each launchctl list line), never a
    # substring: plist_name is a prefix of every per-project label, so a
    # substring check would "verify" another project's job (OI-1721).
    verify = subprocess.run(
        ["launchctl", "list"], capture_output=True, text=True,
    )
    loaded_labels = set()
    for line in (verify.stdout or "").splitlines():
        fields = line.split()
        if fields:
            loaded_labels.add(fields[-1])
    if resolved_label in loaded_labels:
        print(f"  installed launchd agent: {resolved_label}")
    else:
        print(
            f"  warning: {resolved_label} not found in launchctl list after load "
            f"— check {dest}"
        )

    return True


def _install_gate_obligation_runner(vnx_home: str, project_id: str = "") -> bool:
    """Install the gate-obligation-runner launchd plist (OI-917).

    Thin wrapper over ``_install_launchd_agent`` — kept as its own name/
    signature because tests and callers address it directly.
    """
    return _install_launchd_agent(
        vnx_home, "com.vnx.gate-obligation-runner", project_id=project_id
    )


def _install_ledger_health_runner(vnx_home: str, project_id: str = "") -> bool:
    """Install the ledger-health launchd plist (OI-1409).

    ``scripts/ledger_health.py`` is read-only reconciliation tooling that
    existed with nothing ever invoking it — this gives it the same launchd
    drive OI-917 already gave gate-obligation-runner, on its own cadence
    (see the plist's comment block for the interval rationale). One job per
    project (OI-1942): the Label carries ``project_id``, so a second project's
    ``vnx init`` installs its own job instead of replacing the first one.
    Thin wrapper over ``_install_launchd_agent``, mirroring
    ``_install_gate_obligation_runner``.
    """
    return _install_launchd_agent(
        vnx_home, "com.vnx.ledger-health", project_id=project_id
    )


def _install_receipt_processor_runner(vnx_home: str, project_id: str = "") -> bool:
    """Install the receipt-processor launchd plist (golf C, C3, OI-1509/OI-1510).

    Thin wrapper over ``_install_launchd_agent``, mirroring
    ``_install_gate_obligation_runner`` and ``_install_ledger_health_runner``
    — the same wiring, not a fourth mechanism. Closes the gap the template
    (``scripts/launchd/com.vnx.receipt-processor.plist``, shipped in #1769)
    and the guard (``scripts/launchd/launchd_project_scope.py``) already
    covered, but that ``vnx init`` never called.
    """
    return _install_launchd_agent(
        vnx_home, "com.vnx.receipt-processor", project_id=project_id
    )


def _install_cleanup_reviewed_worktrees_runner(
    vnx_home: str, project_id: str = "", *, project_root: str
) -> bool:
    """Install the cleanup-reviewed-worktrees launchd plist (OI-1629 deel c).

    Thin wrapper over ``_install_launchd_agent``, mirroring
    ``_install_receipt_processor_runner`` — the same wiring, not a new
    mechanism. Closes the gap the measured 12-09 launchd job left: that job
    was hard-targeted at one repo (``REPO="$HOME/Development/mission-control"``)
    even though ``scripts/cleanup_reviewed_worktrees.py`` has a ``--repo-root``
    flag, so every other repo's ``.vnx-data/worktrees/`` grew unchecked.

    The worktrees live under each project's own checkout, not under the engine
    root, and a central install shares one engine across many projects. The
    caller names the checkout (``vnx init`` passes the directory it initialises);
    there is no fallback to the engine root, so a job can never sweep the
    engine install (OI-1629 B).
    """
    if not (project_root or "").strip():
        raise RuntimeError(
            "cleanup-reviewed-worktrees needs the project checkout (project_root); "
            "refusing to fall back to the engine root"
        )
    return _install_launchd_agent(
        vnx_home,
        "com.vnx.cleanup-reviewed-worktrees",
        project_id=project_id,
        project_root=project_root,
    )


def _seed_daily_metrics_beacon(data_root: Path, project_id: str) -> None:
    """Create the M6 failure signal; preserve existing evidence under its writer's lock."""
    path = data_root / "state/health/daily_metrics.json"
    lock = path.with_suffix(".json.lock")
    _assert_symlink_safe(path, data_root)
    _assert_symlink_safe(lock, data_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Same lock as HealthBeacon. The existence check and atomic write stay inside it.
    with lock.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            path.stat()
        except FileNotFoundError:
            now = datetime.now(timezone.utc)
            _atomic_write(path, json.dumps({
                "component": "daily_metrics", "status": "fail",
                "last_run_ts": int(now.timestamp()), "last_run_iso": now.isoformat(),
                "expected_interval_seconds": 36 * 3600,
                "details": {"project_id": project_id, "reason": "never_measured"},
            }, allow_nan=False) + "\n", data_root)


def _prepare_daily_metrics(vnx_home: str, project_id: str, project_dir: Path, data_root: Path) -> None:
    """Prepare the required job without launchctl; rendering/I/O failures abort init."""
    family = "com.vnx.daily-metrics"
    template = Path(vnx_home) / "scripts/launchd" / f"{family}.plist"
    content = _render_plist_template(
        template.read_text(encoding="utf-8"), family, vnx_home, project_id, str(project_dir)
    )
    label = f"{family}.{project_id}"
    definition = data_root / "launchd" / f"{label}.plist"
    _atomic_write(definition, content, data_root)
    _seed_daily_metrics_beacon(data_root, project_id)
    print(f"  prepared {definition}")
    _print_daily_metrics_note(project_id, label)


def _has_launchd() -> bool:
    return sys.platform == "darwin"


def _print_daily_metrics_note(project_id: str, label: str) -> None:
    """Tell the person who ran init about the nightly job, which init does not install."""
    if not _has_launchd():
        print("\nThe nightly measurement of this project is not available on this system yet.\n")
        return
    print(
        "\nNightly measurement: a job can measure this project every night at 04:10; results go to "
        "the project's data folder, its log to the system's temporary folder.\n"
        f"  init does not install it. Install: vnx daily-metrics install --project-id {project_id}\n"
        f"  Check: launchctl list | grep {label}\n"
        f"  Remove: launchctl disable gui/$(id -u)/{label} && launchctl bootout gui/$(id -u)/{label}\n"
    )


def _print_next_steps_header(project_dir: Path) -> None:
    """``Next steps:``, led by the git commands when the folder is in no work tree (F9)."""
    print("Next steps:")
    state = git_readiness.check_git(project_dir)
    if state.reason == git_readiness.NO_WORK_TREE:
        print("  0. " + state.text.replace("\n", "\n   "))


def _vnx_init_scaffold(project_dir, template, force, set_version, project_id) -> int:
    """Scaffold body of vnx_init (split out so OSError refusals fail clean)."""
    # --- tracked, in-project config (tiny footprint) ----------------------
    vnx_dir = project_dir / ".vnx"
    vnx_dir.mkdir(parents=True, exist_ok=True)

    if _write_project_id_marker(project_dir, project_id):
        print(f"  created {_engine.PROJECT_FILE_NAME} (project_id: {project_id})")
    else:
        print(f"  exists  {_engine.PROJECT_FILE_NAME} (project_id: {project_id})")

    # P8: no profile file is written and an existing one is never deleted or
    # rewritten — the profile is chosen with VNX_GOVERNANCE_PROFILE instead.
    # A config file nothing reads is a lie about a setting that does not exist.
    print(GOVERNANCE_PROFILE_GUIDANCE)

    # --- resolved runtime root (OUTSIDE the project map for fresh installs)
    data_root = _engine.resolve_data_root(project_dir)

    config_path = vnx_dir / "config.yml"
    if not config_path.exists():
        _atomic_write(
            config_path,
            "# Generated by vnx init\n"
            f'project_root: "{project_dir}"\n'
            f'project_id: "{project_id}"\n'
            f'vnx_data_dir: "{data_root}"\n',
            project_dir,
        )
        print(f"  created {config_path.relative_to(project_dir)}")
    else:
        print(f"  exists  {config_path.relative_to(project_dir)}")

    _write_contract(project_dir)
    # --- optional agents/ scaffold (tracked, small) -----------------------
    agents_dir = project_dir / "agents"
    agents_dir.mkdir(exist_ok=True)
    readme_path = agents_dir / "README.md"
    if not readme_path.exists():
        _atomic_write(readme_path, AGENTS_README, project_dir)
        print(f"  created {readme_path.relative_to(project_dir)}")
    else:
        print(f"  exists  {readme_path.relative_to(project_dir)}")

    claude_md = agents_dir / "CLAUDE.md.template"
    if not claude_md.exists():
        _atomic_write(claude_md, CLAUDE_MD_TEMPLATE, project_dir)
        print(f"  created {claude_md.relative_to(project_dir)}")
    else:
        print(f"  exists  {claude_md.relative_to(project_dir)}")

    # --- runtime layout under the resolved state root ---------------------
    for subdir in VNX_DATA_SUBDIRS:
        (data_root / subdir).mkdir(parents=True, exist_ok=True)

    # --- bootstrap runtime DBs so track/pool/dream work immediately ----------
    try:
        _quiet_tables()(_bootstrap_runtime_dbs)(data_root, project_id=project_id)
    except Exception as exc:
        print(f"\n  error: DB bootstrap failed: {exc}", file=sys.stderr)
        print(
            "  Runtime databases could not be initialized. Fix the error above and"
            " run `vnx migrate` to retry.",
            file=sys.stderr,
        )
        return 1

    inside_project = _is_within(data_root, project_dir)

    # --- A-11: .claude/ skeleton, local .vnx-data/, version pin, CLAUDE.md -
    print()
    from plan_scope import FIRST_TRACK_COMMAND
    tmpl_root = _templates_root(template)
    ctx = {
        "project_name": project_dir.name,
        "project_id": project_id, "first_track": FIRST_TRACK_COMMAND,
        "vnx_version": __version__, "engine_root": str(_engine.engine_root()),
    }
    _scaffold_claude_dir(project_dir, tmpl_root, ctx, force)
    # Only create the project-local .vnx-data/ scaffold when the resolved
    # data root is already inside the project directory. For fresh
    # external installs the runtime dirs are under data_root (created
    # above); silently creating a second local .vnx-data/ would cause the
    # next resolver call to prefer it (step-4 "existing dev checkout" branch),
    # contradicting the config and the init output (PR-PIP-2 clean-footprint).
    if inside_project:
        _scaffold_vnx_data_local(project_dir)

    version_action = _write_vnx_version(project_dir, __version__, set_version=set_version)
    if version_action == "preserved":
        existing_pin = (project_dir / ".vnx-version").read_text(encoding="utf-8").strip()
        print(
            f"  preserved .vnx-version ({existing_pin}) — pin is operator-owned, "
            "not reset by --force; use --set-version to repin explicitly"
        )
    elif version_action == "set":
        print(f"  set       .vnx-version ({set_version}) via --set-version")
    else:
        print(f"  created   .vnx-version ({set_version or __version__})")

    _write_root_claude_md(project_dir, tmpl_root, ctx, force)
    _update_gitignore(project_dir)

    # --- D5a: attestation trust-root (.vnx-attest/ + CODEOWNERS entries) ----
    print()
    print("Provisioning attestation trust-root...")
    _provision_attest_trust_root(project_dir, force)

    # --- D5b: gate workflow (.github/workflows/attestation-gate.yml) ---------
    print()
    print("Provisioning attestation gate workflow...")
    _provision_github_workflow(project_dir)

    _prepare_daily_metrics(str(_engine.engine_root()), project_id, project_dir, data_root)

    # --- OI-917: install gate-obligation-runner launchd agent -----------------
    print("Installing launchd agents...")
    try:
        installed = _install_gate_obligation_runner(
            str(_engine.engine_root()), project_id=project_id
        )
        if not installed:
            print("  skipped gate-obligation-runner (plist template not found or install root refused, see above)")
    except (OSError, RuntimeError) as exc:
        print(f"  warning: gate-obligation-runner install failed: {exc}")

    # --- OI-1409: install ledger-health launchd agent -------------------------
    try:
        installed = _install_ledger_health_runner(
            str(_engine.engine_root()), project_id=project_id
        )
        if not installed:
            print("  skipped ledger-health (plist template not found or install root refused, see above)")
    except (OSError, RuntimeError) as exc:
        print(f"  warning: ledger-health install failed: {exc}")

    # --- C3 (golf C): install receipt-processor launchd agent -----------------
    try:
        installed = _install_receipt_processor_runner(
            str(_engine.engine_root()), project_id=project_id
        )
        if not installed:
            print("  skipped receipt-processor (plist template not found or install root refused, see above)")
    except (OSError, RuntimeError) as exc:
        print(f"  warning: receipt-processor install failed: {exc}")

    # --- OI-1629 deel c: install cleanup-reviewed-worktrees launchd agent ------
    try:
        installed = _install_cleanup_reviewed_worktrees_runner(
            str(_engine.engine_root()), project_id=project_id, project_root=str(project_dir)
        )
        if not installed:
            print("  skipped cleanup-reviewed-worktrees (plist template not found or install root refused, see above)")
    except (OSError, RuntimeError) as exc:
        print(f"  warning: cleanup-reviewed-worktrees install failed: {exc}")

    print()
    print(f"Runtime state: {data_root}")
    if inside_project:
        print("  (legacy project-local layout — pre-existing .vnx-data preserved)")
    else:
        print("  (outside the project map — nothing runtime is committed)")

    print()
    print("VNX project initialised.")
    print()
    _print_next_steps_header(project_dir)
    print("  1. Fill in .vnx/project.yml: what this project is for and how you see that it is done\n"
          f"  2. `vnx doctor` says how far the project is\n  3. `{ctx['first_track']}`")
    print("  4. Provision a signing key — see docs/governance/KEY_PROVISIONING.md")

    return 0
