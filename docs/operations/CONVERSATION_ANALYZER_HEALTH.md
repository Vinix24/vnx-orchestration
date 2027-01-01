# Conversation analyzer health and failure causes

The nightly analyzer writes `health/conversation_analyzer.json` under the resolved
project data directory. Its details include `deep_attempts`, `deep_failures`, and
`failure_causes`. A run otherwise marked `ok` becomes `degraded` when more than half
of its attempted deep analyses fail (`deep_failure_majority`). The details then
include `dominant_cause`, selected by highest count, with alphabetical tie breaking.
Missing or malformed cause counts yield `failure cause unavailable`; they do not
clear the degraded state. Invalid attempt/failure counts produce
`deep_counts_invalid`.

The existing `provider_switched_off` and `sessions_due_none_analysed` rules keep
their meaning. Exactly half failing does not trigger the majority rule. A run
already marked `fail` keeps that status, including an entirely failed run reported
by the CLI.

For failed CLI children, the analyzer reads `result`, `errors`, and `subtype` from
stdout JSON before considering meaningful stderr. Known startup notices are not
treated as causes. Without a readable message it records the exit code and a
bounded stdout excerpt. DeepSeek harness diagnostics also retain the cached
preflight balance state. That snapshot is from the beginning of the process, not
a fresh balance measurement at failure time. A refused preflight records its
`key_missing`, `balance_low`, or `balance_unavailable` reason in the cause counters.
Unavailable, malformed, and non-finite balances refuse the spawn.

## Claude account per client group

Restricted sessions run on the login of their client group (`session_accounts`): the rows of every client path
in the text and, for a client session, of its folder; groups on one login share it. Without a usable one nothing
starts: `no_account_row`, `mixed_accounts`, `account_dir_missing` or `transcript_unreadable`. A failed login
defers only its own sessions. `--dry-run`, summary, digest and beacon (`account_counts`) count per row.

**Clients that said no to AI.** `client_refusal_list` in the boundary file names the operator's list of them. It is read for every session, on every lane. A session that waits stays queued; `account_counts` counts it under its reason.

| Reason | Which sessions wait | What to do |
|---|---|---|
| `client_refused` | the folder, summary, prompts or tool input name a client with a no | Nothing. It is analysed after the operator changes the no into a yes. It does not degrade the beacon. |
| `refusal_list_incomplete` | every session that has to do with a client, because a refused client has no folder under a client root | Make that folder (same letters and digits as the name) or correct the name. The WARNING gives the position of the rule. |
| `refusal_list_unusable` | every session | Repair the list, the `client_refusal_list` key or the boundary file. The WARNING gives the kind of error. |

The last two make the beacon `degraded` with that reason and add a line to the digest.

## Sessions that keep waiting

`VNX_ANALYZER_WAIT_ALERT_NIGHTS` (default 3, at least 1, global; an unusable value counts as 3) sets how many
nights a deferred session may wait. Older ones are counted per reason, or as `transcript_gone` when the file no
longer exists (such a session can never be analysed). The digest, the mail and the `conversation_analyzer` beacon
(`waiting_too_long`) carry the numbers. A `client_refused` session keeps that reason, with or without a
transcript. The beacon becomes `degraded` with `sessions_waiting_too_long`, except when only `client_refused` and
`transcript_gone` wait (nobody can end those) or another reason already stands.

## Digest mail

`health/digest_email.json` is `ok` after a mail that went out, otherwise `fail` with the step and the kind of
error. A dry run writes nothing. The last line of the nightly log names every failed step.

| Step | What to do |
|---|---|
| `settings` | Set `VNX_DIGEST_EMAIL` and the password (`VNX_SMTP_PASS` or the keychain item `vnx-smtp-pass`). |
| `connect` | Check `VNX_SMTP_HOST`, the network and port 587. |
| `login` | Make a new app password and store it. |
| `send` | The server refused the message: check the recipient and the sending limits of the account. |
| `build` | The digest could not be composed: see the traceback in the nightly log. |

## Configuration

Analyzer, digest, receipt-classifier and Ollama settings resolve through `config_runtime`:
override > project (for project-scoped keys) > global > environment > default.
`VNX_ANALYZER_LLM` chooses which model does the deep analysis of sessions that are not restricted:
`auto`, `claude-only`, `ollama-only` or `deepseek-harness`. `VNX_ANALYZER_RESTRICTED_CLAUDE_CAP`
caps how many restricted sessions go to Claude per night (empty: 20).
The receipt classifier is off until `VNX_RECEIPT_CLASSIFIER_ENABLED` is `1`.
`VNX_RECEIPT_CLASSIFIER_MODE` is `batch` (default), `per_receipt` or `failures_direct`, and
`VNX_RECEIPT_CLASSIFIER_PROVIDER` names its provider (default `haiku`).
The analyzer strategy defaults to `auto`; its plist still selects `deepseek-harness`
unless a stored global value or override wins. Registered values are read when used.
The nightly scripts use the repository's `vnx config get --raw`; an unavailable command
logs a warning and skips the analysis and the digest email (exit 1); for the receipt classifier it reads off.
SMTP stays on port 587 with the recipient as username; the password stays in env/keychain.
`auto` tries per session `claude-max` (while the backlog is within the cost brake of 50 sessions
and claude has not proved unavailable earlier in the run), then `ollama` (one preflight per run:
`VNX_OLLAMA_HOST` reachable within 2 s, `VNX_OLLAMA_MODEL` in `/api/tags`, the provider switch
allows family `local`). `auto` never picks DeepSeek. `ollama-only` gets the same preflight. A
session with no eligible lane is deferred (`deep_deferred_reason = no_eligible_lane`): not an
attempt, not a failure, queued for the next run, one WARNING per run naming each lane and why it
dropped out, exit 0. Stored no-lane deferrals count in the backlog of the cost brake, and each
Claude call that replays a deferred session, open or restricted, is charged to `--deep-budget`.
Ollama model defaults remain consumer-specific: analyzer `qwen2.5-coder:14b`, adapter/router
`gemma3:27b`, classifier `llama3.1:8b`. A configured model applies to all consumers.

## Measured incident: 21 November 2026

The 01:00–01:09 UTC run's first three DeepSeek calls failed; successes and failures
then interleaved. All 34 failed harness transcripts ended in `tool_use`; the 13
successful transcripts ended in `end_turn`. Preflight reported 11.24 USD, and the
47 DeepSeek ledger rows booked 0.06696735 USD in total, with complete token usage.
This was not a sequence of thirteen successes followed by an exhausted balance.

A replay through the same shared harness builders, with the original analyzer
prompt and `--max-turns 1`, returned exit code 1 and:

```json
{"is_error": true, "subtype": "error_max_turns", "terminal_reason": "max_turns",
 "errors": ["Reached maximum number of turns (1)"], "stop_reason": "tool_use"}
```

There was no `result` field, and stderr held only the unrecognized-model startup
notice. Ignoring `errors` and `subtype` hid the actual stop. The cause now reads
`error_max_turns: Reached maximum number of turns (1)`.

The cause is fixed by offering no tools: deep analysis needs one JSON text answer.
Both Claude-Max and DeepSeek-harness calls use `DEEP_ANALYSIS_PRINT_FLAGS` in
`deep_analyzer.py`: `--max-turns 1 --tools ""`. The empty argument disables all
built-in tools without increasing the turn limit. Both lanes also pass
`--mcp-config '{"mcpServers":{}}' --strict-mcp-config`, excluding inherited MCP
tools. The DeepSeek builder already supplied these MCP flags (including in the
failed replay); the Claude-Max call now supplies them too.

The analyzer's direct CLI path does not call `enforce_daily_budget`; that guard
lives in provider dispatch. No budget, balance threshold, turn limit, model,
provider, or schedule is changed. Failure diagnostics and degraded health remain
in place for other failed calls.
