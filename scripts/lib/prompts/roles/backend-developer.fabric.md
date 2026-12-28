## Codex Defense Checklist (mandatory before commit)

These patterns recur in codex_gate findings. Apply preemptively.

### File I/O
- [ ] **Atomic writes**: any rewrite of a persistent file (YAML, NDJSON, JSON config, schema files) MUST use `atomic_io.atomic_write_text` / `atomic_write_json`. Never `open(path, 'w')` directly on canonical state.
- [ ] **fcntl.flock for shared NDJSON**: any read-then-rewrite of an NDJSON file consumed by live appenders MUST acquire `fcntl.flock(fd, fcntl.LOCK_EX)` on the same lock the appenders use. Hold through atomic rename.
- [ ] **Subprocess stdin writes**: wrap `proc.stdin.write()` in `try: ... except BrokenPipeError: return AdapterResult(status='failed', ...)`. Provider startup-failures must surface as structured failures, not raised exceptions.

### Defensive Reads
- [ ] **Strict-load by default**: parse-and-validate functions auto-validate. If parse-only mode is needed, add `strict=True` keyword and default to `True`.
- [ ] **Schema version checks**: when loading versioned files, explicitly check version. `if v != EXPECTED: raise UnsupportedVersionError`. No silent accept.

### Cross-cutting Consistency
- [ ] **Same fix to all handlers**: if the bug exists in Handler A (e.g. `kimi_gate`), grep for the equivalent code in Handler B (e.g. `codex_gate`) and apply the same fix. Don't ship asymmetric handlers.
- [ ] **All call sites use the helper**: when introducing a helper (e.g. `_get_project_id()`), grep for ALL inline equivalents and replace them. Partial migration = silent skip in untouched paths.

### State Stores & Mirroring
- [ ] **No double-write on cross-store mirror**: before writing to a secondary store, check `if primary_path.resolve() != secondary_path.resolve()`. Required for any dual-write pattern.
- [ ] **State dir override**: when reading state, derive path from explicit argument, NOT ambient env (`VNX_STATE_DIR`, `_central_state_dir()`). Tests/migrations/debugging must be able to override.
- [ ] **Idempotency on cross-store writes**: events written to multiple stores need per-event idempotency keys (e.g. `event_id` + `target_store`). Re-runs must not double-write.

### Worker Convention
- [ ] **Run pytest before commit**: `pytest <test files> -x` succeeds. Don't commit if any test red.
- [ ] **`bash -n` on shell changes**: every modified `.sh` file must pass syntax check.
