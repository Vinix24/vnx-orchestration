# ADR-120 - Everything that waits for CI reads one shared snapshot, and the merge door asks GitHub itself

**Status:** Proposed 2026-12-24 (track `gate-wait-without-polling`, GW-0, dispatch `dlv-d6ce7cff0f9e`). Accepted when it merges.
**Date:** 2026-12-24
**Decided by:** the T0, on the rate-limit failure of 2026-11-08 (OI-2658).
**Cross-refs:** ADR-005 (append-only ledger; the snapshot is a cache, not a ledger), ADR-046 (gate outcomes), ADR-061 (merge door), ADR-063 (unknown is never zero), ADR-088 (merge preflights), ADR-110 (GitHub credentials).

**Deterministic or model.** Everything here is deterministic: a file, a lock, HTTP calls, closed code sets and timestamps. No model takes part.

## Context

Every gate that waits for CI asks GitHub twice a minute, and so does every merge loop. All sessions on this machine share one limit of 5,000 calls an hour. On 2026-11-08 at 16:23Z the GraphQL part was at zero: merge loops, five gates and the pull request step of a builder failed in the same minute. A builder whose push had worked was booked as `dispatch_branch_no_pr`.

Checked in the code of 2026-12-24:

- The gate runner looks up a head with `gh pr view --json baseRefName,headRefOid` (`_pr_base_and_head`, `scripts/gate_runner.py`), and the gate recorder with `gh pr view` (`_gh_pr_view_json`, `scripts/lib/gate_recorder.py`).
- A failed `gh` call in the pull request step is flattened before `pr_enforcement` sees it. `find_open_pr` and `create_pr` (`scripts/lib/gh_pr_ensure.py`) return `None` for every failure, a rate limit included, and `ensure_pr` reports "no open PR found on retry". `_enforce_pr_exists_open_pr` (`scripts/lib/pr_enforcement.py`) books that as `pr_failed`, and `scripts/lib/dispatch_envelope.py` as `dispatch_branch_no_pr`.
- There is no `vnx ci` command. `vnx gate ci` runs `ci_gate`, which reads `gh pr checks` once (`scripts/lib/gate_executor.py`).

Two builds follow this ADR (a snapshot module with `vnx ci wait`, and one reading of a failed `gh` call), and both need the same answers first.

## Decision

**1. No waiter process.** One file per repository and GitHub login under the machine-wide data root holds, for each open pull request: number, head, for exactly that head the newest run of the CI workflow with status and conclusion, and the time of the reading. Whoever needs it and finds it older than 30 seconds takes the file lock and refreshes.
Reason: when the holder dies, the operating system frees the lock and the next reader refreshes. The beacon for a crashed waiter, which the goal of the track asked for, therefore lapses: there is no process left to watch.

**2. One module owns and writes the file.** Folder mode 0700, file mode 0600. The login is part of the name. A login that may not see the repository gets its own error and writes nothing.
Reason: two logins can see different repositories, so one login's view must never answer for another.

**3. One generation at a time.** Data and `ETag` stand in one file, written to a temporary name, synced and renamed. A refresh that got only one of its two answers publishes nothing. A file that cannot be read counts as absent.
Reason: a half or mixed reading would look like a fact.

**4. A refresh is two REST calls** (open pull requests, runs of the workflow), 100 a page, both with the `ETag` of the last answer. A head that is not among the runs gets one call of its own, at most ten per refresh, the longest waiting first. The others are `incomplete`, which is not `no_run`.
Reason: the cost of a refresh stays bounded and does not grow with the number of waiters. A `304` answer does not count against the primary limit: `X-Ratelimit-Used` stayed the same for both calls (measured 2026-12-24).

**5. Nobody waits longer than they asked.** A refresh has 20 seconds. A waiter tries for the lock no longer than its own deadline and then ends as not known, with the reason `refresh_busy`.
Reason: a slow or stuck refresh by another process must not stretch a caller's deadline.

**6. Words for not knowing.** `no_run`, `incomplete`, `rate_limited`, `refresh_busy` and `unreadable` are never success and never failure. On a rate limit the file gets `blocked_until` from the response header, and nobody calls before it. A secondary limit without a reset time waits 60 seconds, doubling to 15 minutes. `not_found` needs proof: a complete answer without the pull request, for a repository that could be read. No access is `failed`.
Reason: a missing answer says nothing about CI. The reset stands in `X-Ratelimit-Reset`, in epoch seconds, next to `X-Ratelimit-Remaining` (measured 2026-12-24). A refused answer is documented by GitHub, not measured: 403 or 429 with `X-Ratelimit-Remaining: 0` for the primary limit, and with `Retry-After` or without any header for a secondary one.

**7. The merge door never reads the snapshot.** It asks GitHub itself, at the moment of the merge, for the exact head. The snapshot only says when asking is worth it.
Reason: a stale or changed file can then make someone wait too long or try too early, and can let nothing through.

The merge path today is `scripts/pr_merge.py`, the local modules it imports (in its header or inside a function), and the files of its `_DOOR_INTEGRITY_PATHS`:

- From `scripts/lib/`: `ci_contexts`, `config_store_db`, `contract_invalid_ledger`, `dispatch_register`, `file_scope_overlap`, `forge`, `forge_check_run`, `forge_gate_publisher`, `forge_protection_drift`, `gate_obligations`, `gate_profile`, `governance_receipts`, `main_window`, `merge_preflight_adr_check`, `merge_preflight_ci_check`, `merge_preflight_merge_result`, `merge_preflight_stability`, `merge_result_gate`, `merge_result_store`, `merge_target`, `morning_pause_gate`, `optional_features`, `pr_size_policy`, `review_risk_class`, `review_seat_evaluation`, `review_vendor`, `vnx_paths`.
- From `scripts/`: `closure_verifier`, `open_items_manager`.

A test pins that no module of this list imports the snapshot module. It reads direct imports of the listed files only: the transitive closure of `pr_merge.py` also reaches the gate runner, which may wait on the snapshot.

**8. The snapshot holds numbers, heads, status, times and fixed codes.** It never holds the text of `gh`. What `gh` said goes to the terminal through `secret_patterns.mask`.
Reason: that text can carry a credential or a private name, and a file outlives the terminal.

## Consequences

- Waiting costs calls per refresh instead of per waiter. A result can be up to 30 seconds old, plus the time of a refresh.
- **Not solved:** the order after CI, which lives outside this repository, and a limit used up by something else than waiting.
- **Measured by:** calls per waiting pull request and hour, and the time between the end of CI and the next step. Success is at most a tenth of the calls at five or more waiters, and no longer delay.

## Alternatives

- **A daemon with a beacon.** It adds a process to start, watch and restart, for work that any reader can do under a lock.
- **Polling every 180 seconds.** It is two minutes slower per gate, and the calls still grow with the number of waiters.
- **A webhook.** GitHub would need an address that reaches this machine.
- **Trying again three times.** On 8 November the limit lasted longer than any retry.
