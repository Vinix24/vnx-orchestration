- Pre-push check (ci-red-rounds-prevented R4): the output of a project's `pre_push_command` now goes
  into the red record, masked and capped, so a consumer sees the failing test and not only `exited N`.
  - The worker footer says to run the check in the background.
  - New runbook `docs/operations/CONSUMER_PRE_PUSH.md`. `.vnx/config.yml` has to be committed, or a
    builder worktree does not see the command.
