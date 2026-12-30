"""Build the unified read-only federation view DB.

Attaches each registered project's `quality_intelligence.db` and
`runtime_coordination.db` in `?mode=ro` and materializes a small set of
unified views in `~/.vnx-aggregator/data.db`.

`dispatch_tracker.db` was unified into quality_intelligence.db's
dispatch_experiments table at V18 (scripts/quality_db_init.py::_migrate_v18)
and is formally retired — it is not a real source DB on any project, and
listing it in SOURCE_DBS produced a permanent, unfixable "N-1/N dbs present"
result in --dry-run diagnostics for every project (OI: absence-is-loud D5).

Read-only at the source: writes only happen against the central view DB
under `~/.vnx-aggregator/`. The operator can delete that directory at
any moment without data loss.

Also creates ``coordination_events_unified`` — a SQLite table fed from
per-project ``t0_receipts.ndjson`` files via the Wave 5 receipt_tail reader.
Schema: project_id TEXT, dispatch_id TEXT, event_type TEXT, timestamp TEXT,
payload_json TEXT.

CLI:
    python3 scripts/aggregator/build_central_view.py            # build
    python3 scripts/aggregator/build_central_view.py --dry-run  # plan only
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, List

from scripts.aggregator import (
    DEFAULT_AGGREGATOR_DB,
    DEFAULT_AGGREGATOR_DIR,
    DEFAULT_REGISTRY_PATH,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
from identity_block import UNKNOWN  # noqa: E402
LOG = logging.getLogger("vnx.aggregator.build")

SOURCE_DBS = ("quality_intelligence.db", "runtime_coordination.db")

# Tables we materialize into the unified view. Each entry: (source_db, table, has_project_id).
# Tables marked has_project_id=True already carry a `project_id` column post-Phase 0; for
# legacy rows where the value is NULL we synthesize from the project's slug.
UNIFIED_TABLES: tuple[tuple[str, str, bool], ...] = (
    ("quality_intelligence.db", "success_patterns", True),
    ("quality_intelligence.db", "antipatterns", True),
    ("quality_intelligence.db", "dispatch_metadata", True),
    ("runtime_coordination.db", "dispatches", True),
    ("runtime_coordination.db", "terminal_leases", True),
)


@dataclass(frozen=True)
class ProjectEntry:
    name: str
    path: Path
    project_id: str
    # Optional override for projects whose governance state does NOT live at the
    # default `path/.vnx-data` — e.g. vnx-orchestration, whose real data is the
    # home-dir central store `~/.vnx-data/vnx-dev` (the default resolves to a 56 KB
    # stale repo-local DB, so a path-only registry would silently import 0 rows).
    # All call sites construct ProjectEntry with keyword args, so this trailing
    # optional field is backward-compatible.
    data_dir_override: "Path | None" = None

    @property
    def data_dir(self) -> Path:
        """The project's `.vnx-data` dir — the override if set, else `path/.vnx-data`."""
        return self.data_dir_override if self.data_dir_override is not None else self.path / ".vnx-data"

    @property
    def state_dir(self) -> Path:
        return self.data_dir / "state"


_SLUG_RE = re.compile(r"[^a-z0-9]+")


def synthesize_project_id(name: str) -> str:
    """Slugify a project name into a `project_id` token.

    `[^a-z0-9]+` -> `-`, trimmed of leading/trailing dashes, max 32 chars.
    """
    slug = _SLUG_RE.sub("-", name.lower()).strip("-")
    if not slug:
        raise ValueError(f"Cannot synthesize project_id from empty name: {name!r}")
    return slug[:32]


def load_registry(path: Path) -> list[ProjectEntry]:
    """Load `~/.vnx/projects.json` and return resolved `ProjectEntry` rows.

    Tolerates the schema_v1 format (no explicit `project_id`) — synthesizes
    from `name`. Raises FileNotFoundError if the registry is missing.
    """
    raw = json.loads(path.read_text())
    out: list[ProjectEntry] = []
    for entry in raw.get("projects", []):
        name = entry["name"]
        proj_path = Path(entry["path"]).expanduser()
        pid = entry.get("project_id") or synthesize_project_id(name)
        _dd = entry.get("data_dir")
        data_dir_override = Path(_dd).expanduser() if _dd else None
        out.append(ProjectEntry(
            name=name, path=proj_path, project_id=pid, data_dir_override=data_dir_override,
        ))
    return out


def attach_readonly(con: sqlite3.Connection, alias: str, db_path: Path) -> None:
    """Attach `db_path` to `con` under `alias` in read-only mode (`?mode=ro`)."""
    uri = f"file:{db_path}?mode=ro"
    con.execute(f"ATTACH DATABASE ? AS {alias}", (uri,))


def _table_exists(con: sqlite3.Connection, alias: str, table: str) -> bool:
    cur = con.execute(
        f"SELECT 1 FROM {alias}.sqlite_master WHERE type='table' AND name=?",
        (table,),
    )
    return cur.fetchone() is not None


def _column_names(con: sqlite3.Connection, alias: str, table: str) -> list[str]:
    cur = con.execute(f"PRAGMA {alias}.table_info({table})")
    return [row[1] for row in cur.fetchall()]


def _create_unified_table(con: sqlite3.Connection, table: str, columns: list[str]) -> None:
    # Drop & recreate so the run is fully idempotent and tolerant of column drift.
    con.execute(f"DROP TABLE IF EXISTS {table}_unified")
    col_defs = ", ".join(f'"{c}"' for c in columns)
    con.execute(f"CREATE TABLE {table}_unified ({col_defs})")


_POOL_STATE_DDL = """
CREATE TABLE IF NOT EXISTS pool_state_unified (
    project_id    TEXT NOT NULL,
    pool_id       TEXT NOT NULL,
    min_workers   INTEGER NOT NULL DEFAULT 0,
    max_workers   INTEGER NOT NULL DEFAULT 0,
    scaling_policy TEXT NOT NULL DEFAULT '',
    active_count  INTEGER NOT NULL DEFAULT 0,
    reaped_count  INTEGER NOT NULL DEFAULT 0,
    last_join_at  TEXT
)
"""

_POOL_STATE_INSERT = """
INSERT INTO pool_state_unified
    (project_id, pool_id, min_workers, max_workers, scaling_policy,
     active_count, reaped_count, last_join_at)
VALUES (?, ?, ?, ?, ?, ?, ?, ?)
"""

_POOL_STATE_QUERY = """
SELECT
    pc.project_id,
    pc.pool_id,
    pc.min_workers,
    pc.max_workers,
    pc.scale_policy AS scaling_policy,
    COUNT(CASE WHEN m.id IS NOT NULL AND m.released_at IS NULL THEN 1 END)     AS active_count,
    COUNT(CASE WHEN m.released_at IS NOT NULL THEN 1 END)                      AS reaped_count,
    MAX(m.joined_at) AS last_join_at
FROM {alias}.pool_config pc
LEFT JOIN {alias}.worker_pool_membership m
    ON m.pool_id = pc.pool_id AND m.project_id = pc.project_id
GROUP BY pc.project_id, pc.pool_id
"""


def build_pool_state_unified(
    con: sqlite3.Connection,
    projects: List[ProjectEntry],
) -> int:
    """Materialize pool_state_unified by cross-project attach of runtime_coordination.db.

    Drops and recreates the table each run for full idempotency. Read-only
    attaches ensure no writes to source project DBs.
    """
    con.execute("DROP TABLE IF EXISTS pool_state_unified")
    con.execute(_POOL_STATE_DDL)

    inserted = 0
    for idx, proj in enumerate(projects):
        src_path = proj.state_dir / "runtime_coordination.db"
        if not src_path.is_file():
            continue
        alias = f"pool_src_{idx}"
        try:
            attach_readonly(con, alias, src_path)
        except sqlite3.Error as exc:
            LOG.warning(
                "build_pool_state_unified: attach failed project=%s err=%s",
                proj.project_id,
                exc,
            )
            continue

        try:
            if not _table_exists(con, alias, "pool_config"):
                LOG.debug(
                    "build_pool_state_unified: pool_config absent in project=%s, skipping",
                    proj.project_id,
                )
                continue

            has_membership = _table_exists(con, alias, "worker_pool_membership")
            if has_membership:
                query = _POOL_STATE_QUERY.format(alias=alias)
            else:
                query = f"""
                    SELECT
                        pc.project_id,
                        pc.pool_id,
                        pc.min_workers,
                        pc.max_workers,
                        pc.scale_policy,
                        0 AS active_count,
                        0 AS reaped_count,
                        NULL AS last_join_at
                    FROM {alias}.pool_config pc
                    GROUP BY pc.project_id, pc.pool_id
                """

            rows = con.execute(query).fetchall()
            normalized = [
                (
                    (r[0] or proj.project_id),
                    r[1], r[2], r[3], r[4], r[5], r[6], r[7],
                )
                for r in rows
            ]
            if normalized:
                con.executemany(_POOL_STATE_INSERT, normalized)
                inserted += len(normalized)

        except sqlite3.Error as exc:
            LOG.warning(
                "build_pool_state_unified: query failed project=%s err=%s",
                proj.project_id,
                exc,
            )
        finally:
            con.commit()
            con.execute(f"DETACH DATABASE {alias}")

    con.commit()
    return inserted


_COORD_EVENTS_DDL = """
CREATE TABLE IF NOT EXISTS coordination_events_unified (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT NOT NULL,
    dispatch_id TEXT NOT NULL DEFAULT '',
    event_type TEXT NOT NULL DEFAULT '',
    timestamp TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}'
)
"""

_COORD_EVENTS_INSERT = """
INSERT INTO coordination_events_unified
    (project_id, dispatch_id, event_type, timestamp, payload_json)
VALUES (?, ?, ?, ?, ?)
"""


def build_coordination_events_unified(
    con: sqlite3.Connection,
    projects: List[ProjectEntry],
) -> int:
    """Populate coordination_events_unified from per-project t0_receipts.ndjson.

    Idempotent: drops and recreates the table on each call so calling twice
    produces the same row count (OI-1477).
    """
    con.execute("DROP TABLE IF EXISTS coordination_events_unified")
    con.execute(_COORD_EVENTS_DDL)

    inserted = 0
    for proj in projects:
        receipt_path = proj.state_dir / "t0_receipts.ndjson"
        if not receipt_path.exists():
            continue
        try:
            text = receipt_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            LOG.warning("build_coordination_events_unified: cannot read %s: %s", receipt_path, exc)
            continue

        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                raw = json.loads(line)
            except json.JSONDecodeError as exc:
                LOG.warning(
                    "build_coordination_events_unified: malformed JSON in %s: %s",
                    receipt_path,
                    exc,
                )
                continue

            dispatch_id = raw.get("dispatch_id") or ""
            event_type = raw.get("event_type") or raw.get("event", "")
            timestamp = raw.get("timestamp") or ""
            stamped = raw.get("project_id")
            project_id = proj.project_id if stamped in (None, "", UNKNOWN) else stamped
            payload = {k: v for k, v in raw.items() if k not in (
                "dispatch_id", "event_type", "timestamp", "project_id", "event",
            )}
            con.execute(
                _COORD_EVENTS_INSERT,
                (project_id, dispatch_id, event_type, timestamp, json.dumps(payload)),
            )
            inserted += 1

    con.commit()
    return inserted


def materialize_views(
    view_db_path: Path,
    projects: list[ProjectEntry],
    *,
    dry_run: bool = False,
) -> dict:
    """Build the unified view DB. In dry-run mode, only plan and emit a report."""
    plan: dict = {"view_db": str(view_db_path), "projects": []}

    if dry_run:
        return _plan_dry_run(plan, projects)

    view_db_path.parent.mkdir(parents=True, exist_ok=True)
    if view_db_path.exists():
        view_db_path.unlink()

    con = sqlite3.connect(view_db_path, uri=False)
    try:
        con.execute("PRAGMA journal_mode=WAL")
        # Create per-table aggregates by attaching every project for one source DB,
        # collecting the union of columns, then copying.
        for source_db, table, has_pid in UNIFIED_TABLES:
            _materialize_table(con, plan, projects, source_db, table, has_pid)

        # Materialize pool_state_unified from per-project runtime_coordination.db.
        pool_rows = build_pool_state_unified(con, projects)
        plan["pool_state_rows"] = pool_rows
        LOG.info("materialized pool_state_unified rows=%d", pool_rows)

        # Populate coordination_events_unified from per-project NDJSON receipts.
        coord_rows = build_coordination_events_unified(con, projects)
        plan["coordination_events_rows"] = coord_rows
        LOG.info("materialized coordination_events_unified rows=%d", coord_rows)

        con.commit()
    finally:
        con.close()

    plan["dry_run"] = False
    return plan


def _plan_dry_run(plan: dict, projects: list[ProjectEntry]) -> dict:
    for proj in projects:
        attached: list[dict] = []
        for db_name in SOURCE_DBS:
            src = proj.state_dir / db_name
            attached.append({"db": db_name, "path": str(src), "exists": src.is_file()})
        plan["projects"].append(
            {
                "name": proj.name,
                "project_id": proj.project_id,
                "attached": attached,
            }
        )
        print(
            f"DRY-RUN: would attach project={proj.project_id} "
            f"path={proj.path} ({sum(1 for a in attached if a['exists'])}/"
            f"{len(SOURCE_DBS)} dbs present)",
            file=sys.stderr,
        )
    plan["dry_run"] = True
    return plan


def _attach_table_sources(
    con: sqlite3.Connection,
    projects: list[ProjectEntry],
    source_db: str,
    table: str,
) -> tuple[dict[str, list[str]], list[tuple[str, ProjectEntry]]]:
    per_project_cols: dict[str, list[str]] = {}
    attached_aliases: list[tuple[str, ProjectEntry]] = []
    for idx, proj in enumerate(projects):
        src_path = proj.state_dir / source_db
        if not src_path.is_file():
            continue
        alias = f"src_{idx}"
        try:
            attach_readonly(con, alias, src_path)
        except sqlite3.Error as exc:
            LOG.warning("attach failed project=%s db=%s err=%s", proj.project_id, source_db, exc)
            continue
        attached_aliases.append((alias, proj))
        if _table_exists(con, alias, table):
            per_project_cols[alias] = _column_names(con, alias, table)
    return per_project_cols, attached_aliases


def _union_columns(per_project_cols: dict[str, list[str]], has_pid: bool) -> list[str]:
    union_cols: list[str] = []
    for cols in per_project_cols.values():
        for c in cols:
            if c not in union_cols:
                union_cols.append(c)
    if has_pid and "project_id" not in union_cols:
        union_cols.append("project_id")
    return union_cols


def _copy_project_rows(
    con: sqlite3.Connection,
    alias: str,
    proj: ProjectEntry,
    table: str,
    union_cols: list[str],
    source_cols: list[str],
    has_pid: bool,
) -> int:
    # Build a column list that matches `union_cols`; missing cols get NULL.
    select_parts: list[str] = []
    for c in union_cols:
        if c in source_cols:
            select_parts.append(f'"{c}"')
        elif c == "project_id":
            select_parts.append(f"'{proj.project_id}'")
        else:
            select_parts.append("NULL")
    select_sql = (
        f"SELECT {', '.join(select_parts)} FROM {alias}.{table}"
    )
    rows = con.execute(select_sql).fetchall()
    if has_pid:
        pid_idx = union_cols.index("project_id")
        rows = [
            tuple(
                proj.project_id if i == pid_idx and v in (None, "") else v
                for i, v in enumerate(r)
            )
            for r in rows
        ]
    if rows:
        placeholders = ", ".join("?" for _ in union_cols)
        quoted = ", ".join(f'"{c}"' for c in union_cols)
        con.executemany(
            f"INSERT INTO {table}_unified ({quoted}) VALUES ({placeholders})",
            rows,
        )
    return len(rows)


def _materialize_table(
    con: sqlite3.Connection,
    plan: dict,
    projects: list[ProjectEntry],
    source_db: str,
    table: str,
    has_pid: bool,
) -> None:
    per_project_cols, attached_aliases = _attach_table_sources(con, projects, source_db, table)

    if not per_project_cols:
        for alias, _ in attached_aliases:
            con.execute(f"DETACH DATABASE {alias}")
        return

    union_cols = _union_columns(per_project_cols, has_pid)
    _create_unified_table(con, table, union_cols)

    row_total = 0
    per_proj: dict = {}
    for alias, proj in attached_aliases:
        if alias not in per_project_cols:
            continue
        copied = _copy_project_rows(
            con, alias, proj, table, union_cols, per_project_cols[alias], has_pid
        )
        row_total += copied
        per_proj[proj.project_id] = copied

    # Commit & close any implicit txn before DETACH; otherwise SQLite
    # rejects the DETACH because the attached DB is still locked.
    con.commit()
    for alias, _ in attached_aliases:
        con.execute(f"DETACH DATABASE {alias}")

    plan["projects"].append(
        {"table": f"{table}_unified", "rows": row_total, "per_project": per_proj}
    )
    LOG.info("materialized %s_unified rows=%d", table, row_total)


def _default_view_db_path() -> Path:
    return Path(DEFAULT_AGGREGATOR_DIR).expanduser() / DEFAULT_AGGREGATOR_DB


def _default_registry_path() -> Path:
    return Path(DEFAULT_REGISTRY_PATH).expanduser()


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Plan only; no writes to view DB")
    parser.add_argument("--registry", type=Path, default=None, help="Override path to projects.json")
    parser.add_argument("--view-db", type=Path, default=None, help="Override view DB path")
    parser.add_argument("--json", action="store_true", help="Emit plan/result as JSON to stdout")
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument(
        "--read-write-pad",
        type=Path,
        default=None,
        metavar="VNX_DATA_DIR",
        help=(
            "Read central state from the Wave 5 write-pad aggregator instead of scanning "
            "SQLite DBs. Provide the .vnx-data directory written by StateAggregator."
        ),
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    if args.read_write_pad is not None:
        from scripts.aggregator.state_aggregator import StateAggregator

        agg = StateAggregator(args.read_write_pad)
        result = agg.read_central()
        if args.json:
            print(json.dumps(result, indent=2, default=str))
        return 0

    registry_path = args.registry or _default_registry_path()
    view_db_path = args.view_db or _default_view_db_path()

    try:
        projects = load_registry(registry_path)
    except FileNotFoundError:
        print(f"ERROR: registry not found at {registry_path}", file=sys.stderr)
        return 2

    plan = materialize_views(view_db_path, projects, dry_run=args.dry_run)
    if args.json:
        print(json.dumps(plan, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
