# CI measurement templates (ADR-097)

Paste one of `junit-pytest.yml`, `junit-vitest.yml` or `junit-jest.yml` into the job of your
PR workflow that runs the tests. The nightly `ci_run` record reads the uploaded JUnit per attempt.

## Adapter keys (ADR-097 section 3)

| Key | Unset means |
|---|---|
| `VNX_CI_WORKFLOWS` | Comma-separated PR-CI workflow names. Unset: every workflow with a PR run counts. |
| `VNX_CI_JUNIT_ARTIFACT` | Artifact name. Unset: test fields are unknown with `junit_not_configured`. Set it to the template's `name:` (`vnx-junit`); the match is exact. |
| `VNX_CI_IMPACT_CMD` | ADR-074 impact-selection hook, not needed to measure CI. Unset: every PR runs the full suite. |

`VNX_CI_RECORD_MAX_CALLS` (default 1000) is the framework's GitHub call budget per project per
night, not an adapter key.

Set a key for the project with
`vnx config set VNX_CI_JUNIT_ARTIFACT vnx-junit --reason "<why>"` (some keys also need
`--approval-id`).

## Reruns

`actions/upload-artifact@v4` fails a second upload under the same name in the same run, and a
re-run attempt keeps the run id. The reader matches by exact name, so a per-attempt name is not
an option; the templates therefore set `overwrite: true`. That deletes the earlier attempt's
artifact: the comparison with earlier attempts reads `retry_history_unavailable`, while rerun
markers inside the current JUnit still count as retry evidence.

Retention is 14 days, longer than the nightly window (minimum 7).
