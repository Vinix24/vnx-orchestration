# migration-mechanisms

Catalogues six migration surfaces: SQL files, Python appliers, schema manifests, migration helpers, project-ID stamping and the migrate CLI. The inventory classifies touched tables and checks filesystem/git completeness without applying or removing migrations.

Background: [schema-first migration decision](../governance/decisions/ADR-009-schema-first-migrations.md), [migration runbook](../operations/migration-rollback-runbook.md).

## Failure it prevents

Without this inventory a SQL migration could sit on disk but untracked in git, an applier could exist with no registered surface, or a touched table could carry an unknown `central_db` value, and nobody would see it. `verify_complete` compares the filesystem with `git ls-files` over one root and reports each gap as a violation; `build_inventory` classifies the touched tables. Both are read-only: they report and never apply or remove a migration. No catalogue row yet.

## Entry points

[`scripts/lib/migration_inventory.py::build_inventory`](../../scripts/lib/migration_inventory.py), [`scripts/lib/migration_inventory.py::verify_complete`](../../scripts/lib/migration_inventory.py).

## Tests

[tests/test_migration_inventory.py](../../tests/test_migration_inventory.py), [tests/test_migration_inventory_completeness.py](../../tests/test_migration_inventory_completeness.py).

## Decisions

[ADR-007](../governance/decisions/ADR-007-multitenant-project-id-stamping.md), [ADR-009](../governance/decisions/ADR-009-schema-first-migrations.md).

## Flag

`VNX_MIGRATION_SYSTEM` — read-only registry selector, default `manifest`; consolidation remains parked.
