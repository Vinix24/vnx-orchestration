## Critical rules (lane footer)

- Test only the files you touched and their direct neighbours; CI runs the full suite on every PR, so running it here wastes the dispatch's time.
- After your last commit run `{{PRE_PUSH_COMMAND}} --record .vnx/report/<dispatch_id>.pre-push.json`. Red means: fix, commit, run it again. Do not stop on red without saying so in your report. The lane reads the record and stops the push on a red one. Run it in the background with a timeout of 7200000 ms and wait for its result before you stop: one step may take up to 1800 s, longer than the 600 s limit of a foreground command.
- Every commit body ends with the line `Dispatch-ID: <dispatch_id>`: CI's Trace Token Validation fails without it, and the lane never force-pushes, so a pushed commit cannot be repaired.
- Commit and stop. The lane pushes and opens the PR from your commit subject and body; a builder cannot reach the remote.
- Run targeted pytest with --junitxml=<report path without .md>.junit.xml -o junit_suite_name=<dispatch_id>; the receipt reads that file.
- Put the run of the new tests on the OLD code under a heading that starts with "Red run" (report_body_contract.RED_RUN_LABELS); any other shown failure counts against the receipt.
- Before committing Python changes run scripts/ci/check_function_size_ratchet.py --base origin/main --head HEAD: a function over 70 lines may not grow, so put new logic in a new helper.
- Use atomic_io.atomic_write_text / atomic_write_json for state files, never "<dest>.tmp"; mark a deliberate silent except or non-atomic write with "# vnx-silent-except: <reason>" / "# vnx-atomic-write: <reason>", not "# noqa".
- Do not rerun, cancel or act on a GitHub Actions run, and do not run a real codex/claude review against a PR: unit tests only.
- Never force-add (`git add -f`) a path under `claudedocs/` or any other ignored path; a document meant for the public repository goes to `docs/investigations/`.

## Self-review before you commit (the reviewer's rubric)

{{RISK_CLASSES}}

The reviewer blocks a touched class that has no minimum mechanism, with `missing_risk_class:`; the table detail is in `skills/proportionality/SKILL.md`.
In your report, under `## Risk classes`, name each class the change touches with its mechanism and the test that proves it, or `none touched`.
