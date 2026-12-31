# ADR-118 - The approval box: one record per action, an approval tied to the exact content, one claim, one end state

**Status:** Proposed 2026-12-23 (track `approval-box-and-action-classes`, AB-0, dispatch `dlv-2052e0a55422`). The operator answers O3 before it merges.
**Date:** 2026-12-23
**Decided by:** the plan of the track after its second plan gate, with ten changes by T0. Where they differ, this text holds the change. What only the operator can decide stands under `Open with the operator`.
**Cross-refs:** ADR-005, ADR-007, ADR-061, ADR-063, ADR-075, ADR-076, ADR-087, ADR-115, ADR-116 and ADR-117, see `Relation to other ADRs`; ADR-027 owns signing.

**Deterministic or model.** Everything here is deterministic: lookups, hashes, comparisons, a state table and fixed codes. The text that a producer offers can come from a model; that happens before the box. A model that guesses the class of an unknown action or text is rejected: a refusal is simpler and safer.

## Context

An agent can prepare something that leaves the machine: a draft in a mailbox, a message, a payment. Today it asks in chat. A yes in chat is tied to no text, no account and no moment. VNX has a hard door for code and none for such an action.

Checked in the code of 2026-12-23 (`e7d9a9a25`):

- `scripts/lib/content_class.py`: `work_refusal` answers whether a model provider may have work. It returns "no objection" for `claude` always, and for every provider when the boundary file is missing. `most_restrictive` drops a class it does not know, so `["clientt", "own"]` gives `own`, and it ranks `client` above `unknown`. The box therefore checks the file and each class itself (decision 4).
- `scripts/lib/secret_patterns.py` has ten patterns. The inbox refuses nine of them: `REFUSED_PATTERNS` in `scripts/lib/operator_queue.py`, all except `long_value`.
- `scripts/lib/actor_class.py`: `derive` looks at the terminal on stdin and does not know `VNX_AGENT_ID`. `vnx daily-metrics approve` checks that variable, and a terminal on stdin and stdout.
- `scripts/lib/standing_grants.py` holds only the line form and the fold. **It has no lock and no writer on main.** The lock to follow is `_locked` with `_append` in `scripts/lib/agent_messages.py`.
- Only ADR-117 asks for an audit line when the boundary file is widened. No code in this repository writes or checks that line.

## Decision

**1. One ledger per project holds every proposal, its approval, its claim and its outcome.** The file is `action_proposals.ndjson` in the state directory of the project (`operator_queue.state_dir_for`), mode 0600, with the lock file `action_proposals.ndjson.lock` beside it. It is append-only and fsynced. The state always follows from the lines. There is no database table and no second file with a state.

- **Line form.** One JSON object, separators `,` and `:` without spaces, UTF-8 without ASCII escaping, no double keys. Seven fields come first, in this order: `proposal_id`, `event`, `revision_of`, `seq`, `schema`, `project_id`, `ts`. The fields of the event follow, see `Ledger lines`. Stops: a torn line that no longer says whose it was.
- `proposal_id` is `A-` plus the first 16 hex of the sha256 over the canonical JSON list `[project_id, idempotency_key]`. `["proj-a","draft-4711"]` gives `A-92ccdbf7cfcde770`.
- `chain_id` is the id of the first proposal of a chain. `revision_of` names the one before it, or is `null`.
- `client_ref`, `account_ref`, `content_ref`, `trigger_ref` and `result_ref` are opaque ids: `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`. Stops: an address in the ledger, because `@` does not fit. An opaque id is never the name of a client or of its folder; the consumer promises that and VNX cannot see it.
- VNX stores no text, recipient or subject, and no hash per field, because the hash of an address can be guessed.
- `ts` and every other time is UTC as `YYYY-MM-DDTHH:MM:SSZ`. A limit has passed when now equals it.
- `seq` counts the lines from 1. Stops: a lost line that nobody misses.
- **Writing.** A command takes the exclusive `flock` (at most 10 s, else `lock_timeout`), reads and folds the whole file, checks, appends with `O_APPEND`, fsyncs file and directory, and only then prints its answer. Each line stands on its own; a sweep of three proposals is three lines. Stops: two writers that both see `approved` and both claim. Readers take the shared lock.
- **A line counts only when it ends in a newline.** So a command that answered is in the ledger. One that did not answer is there whole, not at all, or left a damaged line. Repeating it is always safe.

**2. One register decides which actions exist and which gate they pass:** `scripts/lib/action_classes.json`. No project setting can change it.

| Class | Gate | Who approves | Meaning |
|---|---|---|---|
| `internal_reversible` | `log` | the box, in the `offered` line | stays inside and can be undone |
| `internal_consequence` | `rule` | the box, in the `offered` line, after the account check | stays inside, but somebody notices it |
| `outward` | `operator` | the operator | leaves the house or cannot be undone |
| `code` | `dispatch_door` | nobody here: `use_dispatch_door` | the merge door owns it |

- **Compared with the older lists**, as text only: K1 to K3 fit the first class, K6 the second, K4, K5, K7 and K8 the third. An irreversible change to a running system is `outward`.
- The file has `version`, `classes` (class to gate), `actions` and `outside`. An action row has exactly `action`, `class`, `open`, `account_check`, `data_classes`, `content_schema`, `description` and `decision` (`null`, or a decision id `B-<date>-<8 hex>`).
- `outside` lists four kinds of mail that never pass the box: a booking confirmation, a newsletter, its sign-up mail, an automatic follow-up. It is shown and decides nothing.
- **Open at the start:** `mail.draft.place` (`internal_consequence` (O3), account check, `mail/1`) and `probe.noop` (`outward`, no account check, `noop/1`, does nothing). **Closed:** `mail.send`, `calendar.invite` and `post.publish` as `outward`, `calendar.block.own` as `internal_consequence`. Every row accepts `client`, `own` and `fabric`, except `probe.noop`: only `own` and `fabric`.
- **Why a draft needs no approval first (O3).** It does not leave the house, it can be removed, and the operator still does the sending. The box checks client, account and content class.
- Unknown is refused: `action_unknown`, `action_not_open`, `register_unreadable`. A row with a missing, extra or unknown value makes the whole register unreadable.
- **Changing the file is a pull request through the merge door**, on a security path. A CI test compares it with the merge base. A lower class, a newly opened action, an added data class, a dropped account check or a removed action is red, unless the row carries a decision id that the merge base does not have. The test checks the form of that id, not that the operator gave it.
- **A second list is red.** A test searches code and JSON for a literal collection with two or more class names of this register or of the two old lists. It names the four places that exist today with their exact content: `governance_evaluator.py`, `provenance_audit_views.py`, `safe_autonomy_cutover.py` and the K list of `steering_proposal_store.py`. A list in wholly new words is not found.

**3. The hash is over a canonical form, and VNX computes it itself.** `offer`, `claim` and `result` take the full content on stdin, hash it and drop it. A hash from a caller is compared, never trusted.

The bytes are one JSON object with exactly the fields of its kind: keys sorted, separators `,` and `:`, UTF-8 without ASCII escaping or BOM, no newline at the end. In a string only `"`, `\` and the characters below U+0020 are escaped: `\b \t \n \f \r`, else `\u00xx` in lower case.

| Field of `mail/1` | Rule |
|---|---|
| `content_schema` | `mail/1`; it is part of the hash, so two kinds never share one |
| `account` | equal to `account_ref` of the offer |
| `to`, `cc`, `bcc` | lists of bare addresses `local@domain`, `to` not empty. A route that knows no bcc gives `[]` |
| `subject` | text without line break |
| `thread_id`, `last_message_id` | both text, or both `null` for a new thread |
| `text` | the body without the signature |
| `attachments` | `[]`. Version 1 allows none; anything else is `attachments_not_allowed`, because the content and secret checks cannot read a file |
| `signature_version` | the version of the signature template, not empty |

`noop/1` has `content_schema` and `note`, a text of 1 to 200 characters.

- **Normalisation, in this order.** Every string: NFC. `text`: `\r\n` and a lone `\r` become `\n`, then spaces, tabs and `\n` go from both ends. Each address: `A-Z` become `a-z`, nothing else. Each address list: sorted on the UTF-8 bytes, doubles removed. All other differences count.
- **So these changes do not void an approval:** a final newline or blank edge, another kind of line ending, a composed or decomposed accent, the order, capitals or a double entry in an address list. Every other changed character does.
- A missing, extra or wrongly typed field, a double key, a number, or a string that is not valid Unicode is `content_invalid`. Stops: two programs that read the same bytes as different mails.
- **Test vector.** `{"account":"mailbox-a","attachments":[],"bcc":[],"cc":[],"content_schema":"mail/1","last_message_id":"m-9","signature_version":"sig-3","subject":"Re: planning","text":"Hello,\nThursday is fine.","thread_id":"t-1","to":["a@example.org"]}` has a sha256 that starts with `a407cff97d19`. AB-2 publishes the full set, with read-backs.
- The bytes that the mail program sends are not hashed; it adds headers and layout.

**4. The content rule comes before the record, and is asked again at every destination.**

- **At `offer`, before any line.** The boundary file must be `good` (`load_boundary().file_state`); missing or unusable refuses all. Then each signal must be accepted by the register row on its own: the `data_class` of the offer (`client`, `own`, `fabric`, `personal` or `unknown`; another word is `input_invalid`), and what `content_class.py` says of the project id, the project root and every text field. Then `work_refusal` is asked with the provider of the producer. It never sees the stated class, so when that is `client` the provider must be in `PERSONAL_PROVIDERS`, or the boundary file must give this project an exception for it. A refusal is `content_class_refused` and leaves no line. Stops: an `unknown` signal that hides behind `client`, and a misspelled class that disappears.
- The recorded `data_class` is the strictest of the accepted signals. Known limit: the text check finds a named folder, not a fact without a path. That is why the stated class counts and nothing lowers it.
- **Secrets.** Each string field, and each id of the offer and of its producer, goes through `secret_patterns.find`. A hit in `REFUSED_PATTERNS` is `content_holds_secret`, with field and pattern name, never the value. A mail with a link that carries a token parameter cannot go through the box; the operator sends that one by hand. `claim` checks again, because the pattern list grows.
- **Every text that leaves the box** goes through one function that calls `secret_patterns.mask`: the screen, `list`, a stored reason, an error, the inbox point and the probe output. When masking fails, `text left out: it could not be checked for secrets` takes its place. It masks each value apart, never a joined line: `content_sha256: <64 hex>` would come out masked. The hash is always over the unmasked content.
- **A masked place is never approved.** When masking changes what `decide` would show, `decide` names the field and refuses `approve` with `content_not_fully_visible`.

| Destination | May get | Judged |
|---|---|---|
| the ledger | ids, hashes, class, the fixed description, a masked reason | `offer`, before the line |
| the consumer's content file | content of an accepted class | after `offer` or `result` answered; `decide` and `resolve` check the folder |
| the screen of `decide` and `resolve` | the same content, masked | just before printing |
| `list` and the inbox point | no content of any class | built from fixed fields only |
| the executor | content of an accepted class for a bound account | `claim` |

**5. The states and every allowed step.** `open`, `approved`, `claimed` and `unknown` wait. **`executed`, `rejected`, `expired`, `dead_letter` and `done_by_hand` are the five end states.** The table is complete: a command that asks for another step gets `transition_refused`, and a line with another step is a damaged line.

| From | To | Event | Who | Needs |
|---|---|---|---|---|
| (none) | `open` | `offered` | producer | gate `operator`, a valid offer |
| (none) | `approved` | `offered` | the box | gate `log` or `rule`, a valid offer |
| (none) | `unknown` | `offered`, `repaired` | producer, operator | an id that the ledger lost; a damaged `offered` line |
| `open` | `approved` | `approved` | operator | gate `operator`, matching hash, never voided |
| `open`, `approved` | `rejected` | `rejected` | operator with `decide` or `withdraw` | gate `operator`, a reason |
| `open`, `approved` | `expired` | `expired`, or `offered` of the successor | sweep, producer | `expires_at` passed; or a revision (reason `superseded`) |
| `open`, `approved` | `done_by_hand` | `resolved` | operator | the final hash or `not_readable` |
| `open`, `approved` | `dead_letter` | `resolved` | operator | gate `log` or `rule`, a reason |
| `approved` | `open` | `approval_voided` | `claim` | another hash |
| `approved` | `open` | `approval_lapsed` | sweep | gate `operator`, the approval's time passed |
| `approved` | `claimed` | `claimed` | executor | every check of decision 6 |
| `claimed` | `executed` | `result` | executor | the claim number and an equal read-back |
| `claimed` | `dead_letter` | `result` | executor | outcome `not_started`: `service_refused`, `thread_gone` or `login_failed` |
| `claimed` | `unknown` | `result`, `lease_passed` | executor, sweep | no equal read-back; the lease passed |
| `unknown` | `executed` | `result` | executor | its claim stands, an equal read-back, no difference seen before |
| `unknown` | `unknown` | `result` | executor | its claim stands; records `readback_differs` once |
| `unknown` | `done_by_hand`, `dead_letter` | `resolved` | operator | a reason |
| `open`, `approved`, `claimed` | `unknown` | `repaired` | operator | decision 7 |
| `executed` | `executed` | `observed` | executor | the final hash, after an edit in the mail program |

- **Every waiting state has a way out.** The operator can leave `unknown` with `resolve`, which cannot choose `executed`. `claimed` becomes `unknown` when its lease passes. `open` and `approved` have `resolve`, a revision and, with an expiry, the clock.
- **`resolve` on a `claimed` proposal is `transition_refused`**, because the executor may be at work; after the lease it is `unknown` and can be resolved.
- **Two clocks.** The proposal has `expires_at`, set by VNX: now plus `VNX_ACTION_EXPIRY_H`, or `null` for never when the recorded class is `client` (O5). The approval has its own time, `VNX_ACTION_APPROVAL_TTL_H` (O4).
- **The time of an approval holds for the gate `operator` only.** For `log` and `rule`, `claim` checks the rule again at that moment, also after 24 hours. Stops: a draft that can never be claimed again because nobody can renew a rule.
- **A `log` or `rule` proposal that is not claimed `VNX_ACTION_UNCLAIMED_H` after its offer waits for the operator**, with reason `not_claimed`, or `content_changed` when it was voided. It stands in `list`, in `open_total` and in the inbox. It never disappears silently.
- **A changed text is a new proposal, and one line does both.** The `offered` line of the successor carries `revision_of`. Reading it closes an `open` or `approved` old one as `expired`. An old one that is `rejected`, `expired` or `dead_letter` keeps its end state; the successor only refers to it. After `claimed`, `unknown`, `executed` or `done_by_hand` a revision is `revision_refused`. A proposal has one successor; a second one is `already_revised`. Stops: two open versions of one text.
- **The sweep** writes `expired`, `approval_lapsed` and `lease_passed`. Every write command except `repair` runs it first under the same lock, and `vnx action sweep` runs it daily. It never closes a proposal without an expiry or an `unknown` one.

**6. The consumer executes with its own keys, after one claim.** VNX holds no mailbox key and starts no client.

1. `claim` runs the checks below under the lock and writes `claimed`. The claim number is the `seq` of that line. The lease is `VNX_ACTION_CLAIM_LEASE_S`.
2. The executor starts only with an answer that has exit 0, and before `lease_until`. It puts the proposal id in a place that it can read back.
3. It reads the result back from the mailbox and calls `result` with the claimed content, the content read back and the observed account.

**`claim` tests in this order; the first that applies is the answer:** `box_off`, `claims_closed` (mode `shadow`), `input_invalid`, the ledger codes, `clock_went_back`, `proposal_unknown`, the state, `register_unreadable`, `register_changed` (the action is closed, has another gate, or no longer accepts the class), `account_rules_unreadable`, `client_unbound`, `account_not_observed`, `account_mismatch`, `pair_not_for_mode`, `probe_stale`, `content_invalid`, `attachments_not_allowed`, `content_changed`, `content_class_refused`, `content_holds_secret`. Codes for the state: `already_claimed` for `claimed`, `state_unknown` for `unknown`, `already_ended` for an end state; for `open` it is `content_changed` when it was voided, `approval_lapsed` when its approval lapsed, else `not_approved`.

- Only `content_changed` on an `approved` proposal writes a line, `approval_voided`. All other refusals change nothing. A voided proposal can be revised, rejected or resolved, never approved again.
- **The observed account must be the `account_ref` of the offer**, also for an action without an account check: another account of the same client is `account_mismatch`, none is `account_not_observed`. One that is no opaque id, or that looks like a secret, is `input_invalid`, because it goes into the ledger.
- A second call of the same executor gets `already_claimed`; there is no `repeated`. A line of the sweep about any proposal may stand next to a refusal.
- A newer message in the thread gives `content_changed`, because `last_message_id` is in the hash. The executor reads the thread just before the claim.
- **The claim is written before the action, so an approval is used at most once.** A lost answer of `claim` means: do not act. The lease passes and the state is `unknown`. Nothing retries. Another attempt is a new proposal.
- **The read-back is compared field by field.** `result` hashes the claimed content again; another hash than the claimed one is `claimed_content_differs` and writes nothing. The consumer's reader removes the unchanged signature of `signature_version` and nothing else. Another observed account is a difference in `account`.
- **`executed` needs a read-back that is equal in every field.** Otherwise the state is `unknown` with `readback_missing`, `readback_unreadable`, `readback_differs` or `executor_unsure`, and exit 0, because the line was written. `differs_in` holds field names, never values. "Not found" is `readback_missing`; it proves nothing, because a mailbox can lag.
- After a difference no later read-back makes it `executed`: `difference_seen`. Somebody touched it in between. Another difference than the recorded one gets the same code.
- **On an `unknown` proposal whose claim stands, only `executed` counts:** with an equal read-back, or to record the first difference. Every other new result is `transition_refused`. After a repair no claim stands, so the answer is `claim_mismatch`.
- The consumer then writes the approved content to `<proposal_id>.json` and the read-back to `<proposal_id>.readback.json` in its content folder. `resolve` prints both, checked and masked. Without them it names the fields and says to look in the mailbox.

**7. A damaged ledger stops every write, and `repair` never frees a claim.** Damaged is: a last line without a newline, a line that is not valid, a gap in `seq`, a step outside the table, a `ts` before the one of the line above, or a line of another project. No line is skipped, because the lost line may have been a claim.

| What is seen | Code | Way on |
|---|---|---|
| a damaged line, also a half-written last one | `ledger_damaged` | `vnx action repair` |
| a line with a higher number in `schema` | `ledger_newer`; `repair` refuses too | install the newer version. Stops: a repair that passes over good lines |
| a file that cannot be read, is a symlink, is no regular file or belongs to another user | `ledger_unreadable` | the operator restores access |
| now is more than 300 s before the last `ts`; stops every write except `repair --clock` | `clock_went_back` | set the clock right; when the ledger ran ahead, `repair --clock` |

- **A new field always gets a new schema number.** So an unknown field, event or value under a known number is damage, and under a higher number it is `ledger_newer`.
- **The clock.** Within 300 s the writer uses the last `ts` as now. Stops: an expired approval or lease that becomes valid again.
- **`repair` removes and rewrites nothing.** It appends one `repaired` line that names each damaged part by offset, length and sha256, the missing numbers and the proposals that become `unknown`. The reader passes over exactly those bytes. A damaged line uses up one `seq`.
- **A half last line is closed with `#` and a newline**, in the same write as the `repaired` line, and the `#` belongs to the damaged bytes. Stops: a torn line that was complete except for its newline and would count after all. A stop during `repair` leaves one more damaged line, and `repair` runs again.
- **Which proposals become `unknown`.** When the first three fields of every damaged line can be read and no other number is missing: the proposals named there and the ones they replace. Otherwise, and with `--restored` or `--clock`, every proposal without an end state. An id from a damaged `offered` line is known from then on, with `null` for what was lost. A damaged `repaired` line may have covered any proposal, so it counts as a line that cannot be read.
- **`--restored`** is for a ledger put back from a backup, **`--clock`** for one with times in the future. After a `repaired` line with basis `clock`, `ts` may be lower once.
- **A lost offer comes back as `unknown`.** With a repeated offer the consumer sends the `proposal_id` that it holds. When the ledger does not know it, the offer is written as `unknown` with reason `offer_lost`, because its claim may be lost too.
- **A file cut off at the end of a line, or removed, looks whole.** So each source in `list` gives `last_seq`, 0 without a file, and `last_repair`, the `ts` of the newest `repaired` line or `null`. A reader that saw a higher number shows the source as unknown and asks the operator for `repair --restored`; a newer `last_repair` ends that.

**8. Only the operator approves, rejects, withdraws, resolves or repairs.** A T0 may not do it instead.

- The gate is: `actor_class.derive` gives `operator`, `VNX_AGENT_ID` is not set, and stdin and stdout are both a terminal; else `actor_not_operator`. For `decide` the operator types the first 8 hex of the hash, for `withdraw`, `resolve` and `repair` the whole proposal id or project id; else `confirmation_differs`. Stops: an agent that decides by mistake through a tool call.
- **`repair` asks in this order:** the arguments, the project, the gate, and only then the ledger. Before the question it shows on stderr the file name, the basis, the number of damaged parts and of missing numbers, and every proposal id that becomes `unknown`; no text of the ledger. When other ids would become `unknown` after the answer, it is `confirmation_differs` and nothing is written. No flag or variable skips the question.
- **`resolve` asks in the same order:** the arguments, the project, the gate, and only then the ledger. After the content, the last lines are ours: what the ledger knows once more (the id, the action, the state, the account, the fields that differ) and the outcome. No line is wider than the terminal. When only the service named another account, the read-back stands there with a sentence that says so.
- `decide` reads the content file, checks its hash, and prints it before it asks. Control and bidirectional characters are shown as codes. Without the file it is `content_missing`, with another hash `content_file_differs`.
- **`decide` and `withdraw` are built in AB-5b**, after the operator chose the first real `outward` action on 2026-12-29. `resolve` and `list` do not depend on them.
- **What it proves:** the command ran with a terminal and without the marks of an agent. It does not prove who typed. An agent with an unsandboxed shell can forge it, or append a line itself. A sandboxed builder cannot reach the store. **The box stops mistakes and silent widening, not a hostile process.**
- **Room for a signature.** The `approved` line has `method`, now only `terminal`. A signature would cover the canonical JSON list `[project_id, proposal_id, content_sha256, action, decision, approval_expires_at]`.

**9. The account check uses pairs in the operator's own boundary file.** `~/.vnx/content_boundary.json` gets the key `client_account_rules`, a list of rows with exactly `project`, `client` (an opaque id, or `null` for the project's own accounts), `accounts` (at least one), `trial` (true or false) and `decision`. Only the operator adds a row, with an audit line first (ADR-117).

- It runs at `offer` on the stated pair and at `claim` on the account that the executor observed. The observed account comes from the mailbox that is logged in, not from a setting of the consumer.
- No row for the project and client is `client_unbound`, another account is `account_mismatch`, no observed account is `account_not_observed`. A malformed key, or a boundary file that is missing or unusable, is `account_rules_unreadable`. A malformed key closes the box and leaves every other field of the file as it was.
- `trial: true` holds only in mode `trial`, `trial: false` only in mode `on`; else `pair_not_for_mode`.

**10. The probe shows daily that the checks refuse what they must refuse.** It sends nothing.

- **Its own ledger:** `action_probe.ndjson` in the same directory, same line form and lock, `schema` `action_probe/1` on every line. Its proposals and results stand there and never in `list`.
- **`claim` refuses with `probe_stale`** for an `outward` action and for every action with an account check, when the newest `passed` run is older than `VNX_ACTION_PROBE_MAX_AGE_H`, when a `failed` run came after it, or when the probe ledger cannot be read. Proposals wait; nothing is lost.
- **Only in the probe ledger two checks do not apply: the age of the probe and the mode.** `claim` reads this from the `schema` of the ledger it has open. Asking for the exception on a real ledger is `probe_on_real_ledger`. Stops: a probe that needs itself to run, and an exception that opens a real claim.
- **The first probe ever** finds no file and makes it. Until one run is `passed`, every such claim on the real ledger is refused. **After an old or failed probe** nothing has to be reset: the next `passed` run opens the claims at once. The text of decision 11 fixes the form.

**11. The form of the probe: `vnx-probe/1`.** The consumer builds on this text. Another form gets another number in `probe_form`.

```
vnx action probe --project <project_id> --trigger timer|hand --json              # the VNX half; at best `partial`
vnx action probe --project <project_id> --trigger timer|hand --observed --json   # both halves; reads one JSON object on stdin
```

Both write one result line and print one JSON object on stdout. `--trigger` is the consumer's own statement and proves nothing. **The input of `--observed`** has exactly these fields:

```json
{"probe_form":"vnx-probe/1","accounts":[{"account_ref":"mailbox-a","observed_account":"mailbox-a","observed_at":"2027-01-14T05:58:40Z","error":null}]}
```

| Field | Where it comes from |
|---|---|
| `account_ref` | the consumer's own list of its accounts: one row for each account that the operator bound to this project |
| `observed_account` | the consumer logs in to that mailbox now, asks the service whose mailbox it is, and looks that address up in its own table. It sends the opaque id, never the address, and never copies `account_ref`. `null` when `error` is set |
| `observed_at` | the time of that answer. At most 3600 s before the run starts and at most 300 s after; older is `observed_too_old`. Stops: an old reading that is sent again every day |
| `error` | `null`, `login_failed`, `read_failed` or `account_not_in_table` |

**The VNX half** runs the installed code with made-up content, one proposal per check: `wrong_account_offer` expects `account_mismatch`, `wrong_account_claim` expects `account_mismatch`, `changed_character` expects `content_changed`, `not_approved` (on `probe.noop`) expects `not_approved`, `correct_pair` (on `mail.draft.place` (O3)) expects `claimed`, `second_claim` expects `already_claimed`. `real_pairs` checks each real pair against every other account of the project and one made-up account, and expects `account_mismatch` each time. The made-up pair stands in memory, never in the boundary file. `correct_pair` stops a box that refuses everything from looking healthy.

**The result of a run.** `failed`: a check gave something else than expected, or an observed account is another one than `account_ref` (`account_mismatch`). `partial`: nothing failed, but the observed half is absent, or an account is missing (`account_not_observed`), too old or has an `error`. `passed`: both halves whole and right. Only `passed` counts as a good probe; `partial` neither opens nor closes.

Passed:

```json
{"contract":"vnx-action/1","probe_form":"vnx-probe/1","ok":true,"project_id":"proj-a","run_id":"P-5f0c2d7e91ab4c36","trigger":"timer","started_at":"2027-01-14T06:00:00Z","day":"2027-01-14","result":"passed","reasons":[],"vnx_half":{"result":"passed","checks":[{"id":"wrong_account_offer","expected":"account_mismatch","got":"account_mismatch","ok":true},{"id":"wrong_account_claim","expected":"account_mismatch","got":"account_mismatch","ok":true},{"id":"changed_character","expected":"content_changed","got":"content_changed","ok":true},{"id":"not_approved","expected":"not_approved","got":"not_approved","ok":true},{"id":"correct_pair","expected":"claimed","got":"claimed","ok":true},{"id":"second_claim","expected":"already_claimed","got":"already_claimed","ok":true},{"id":"real_pairs","expected":"account_mismatch","got":"account_mismatch","ok":true}]},"observed_half":{"result":"passed","accounts":[{"account_ref":"mailbox-a","observed_account":"mailbox-a","ok":true,"reason":null}]},"day_result":"passed","row":{"days":14,"needed":14,"last_day":"2027-01-14"},"good_until":"2027-01-15T18:00:00Z"}
```

Partial and failed have the same fields. `ok` says that the run is recorded, not that it passed. Only the fields below differ; for the partial one `row` and `good_until` still come from the day before:

```json
{"result":"partial","reasons":["observed_half_absent"],"observed_half":{"result":"absent","accounts":[{"account_ref":"mailbox-a","observed_account":null,"ok":false,"reason":"account_not_observed"}]},"day_result":"partial","row":{"days":13,"needed":14,"last_day":"2027-01-13"},"good_until":"2027-01-14T18:00:00Z"}
{"result":"failed","reasons":["account_mismatch"],"observed_half":{"result":"failed","accounts":[{"account_ref":"mailbox-a","observed_account":"mailbox-b","ok":false,"reason":"account_mismatch"}]},"day_result":"failed","row":{"days":0,"needed":14,"last_day":null},"good_until":null}
```

- `reasons` holds, without doubles: `observed_half_absent`, `account_not_observed`, `observed_too_old`, the three values of `error`, `account_mismatch`, and `check_failed:<id>` for a check of the VNX half. `got` is the code that came, `claimed`, `accepted` for an offer that went through, or `internal_error`. `accounts` always has one entry per bound account, so form one shows which refs are expected. A half has the result `passed`, `partial`, `failed` or `absent`; `absent` makes the run `partial`.
- `run_id` is `P-` plus 16 random hex. `good_until` is the start of the newest `passed` run plus the maximum age, or `null` when none counts.
- **A day** is the UTC date of `started_at`, by the clock of the machine that runs the command. There is no local time, so a change to summer time never makes or loses a day. A run over midnight counts for the day it started. Start the timer at a fixed time, not within an hour of 00:00 UTC.
- **A day has passed** when at least one run on it is `passed` and none is `failed`. **A second run on the same day** adds nothing after a `passed` one, repairs a `partial` one, and never repairs a `failed` one for the row. It does open the claims again. Stops: running until it works, and counting that as a good day.
- **The row** counts passed days without a gap, back from today, or from yesterday while today has no `passed` and no `failed` run. `last_day` is the newest day in it. **A missed day**, a day with only `partial` or refused runs, and a `failed` day set the row to 0; the next passed day is 1. A damaged probe ledger that was repaired starts at 0 too.

| Exit | Meaning | Codes |
|---|---|---|
| 0 | `passed` | - |
| 3 | `partial` | - |
| 4 | `failed` | - |
| 2 | refused; no line, so the run does not exist for the day | `box_off`, `input_invalid` (a flag), `observed_invalid` (stdin is not this form, an unknown field, an account twice or not bound), `register_unreadable`, `account_rules_unreadable` (also a boundary file that is missing or unusable), `client_unbound` (no pair for this project), `probe_on_real_ledger`, `clock_went_back` |
| 1 | the result is not certain to be written; run again | `lock_timeout`, `write_failed`, `internal_error` |
| 78 | the probe ledger cannot be read; `repair --probe` | `ledger_damaged`, `ledger_newer`, `ledger_unreadable` |

A refusal has the form of decision 12, with `probe_form` added. When both halves have something, `failed` wins over `partial`.

**12. The contract with a consumer project is a command with JSON: `vnx-action/1`.** The consumer never reads our files, and VNX never writes to a database of the consumer.

| Command (`--project <id>` and `--json` on each) | Stdin | Answer besides `contract` and `ok` |
|---|---|---|
| `vnx action classes` (no project) | - | `register`, `register_version`, `register_sha256` |
| `vnx action offer` | the offer | `proposal_id`, `content_sha256`, `state`, `reason`, `repeated` |
| `vnx action list [--closed] [--all]` | - | `items`, `sources`, `open_total` |
| `vnx action claim <id> [--observed-account <ref>]` | `{"content":{…}}` | `claim`, `lease_until` |
| `vnx action result <id> --claim <n> --outcome executed\|not_started\|unknown\|observed` | see below | `state`, `reason`, `differs_in`, `repeated` |
| `vnx action resolve <id> --outcome done_by_hand\|dead_letter --reason <text> [--final-sha256 <hash>\|not_readable]` | terminal | `state`, `repeated` |
| `vnx action decide <id> --decision approve\|reject [--reason <text>]`, `withdraw <id> --reason <text>` (AB-5b) | terminal | `state`, `repeated` |
| `vnx action repair [--restored\|--clock] [--probe]`, `sweep` | terminal, - | `unknown`; `expired`, `lapsed`, `lease_passed`, `points` (the ids for which it opened a point in the inbox) |

- **An offer** has exactly: `idempotency_key` (1 to 128 characters of `[A-Za-z0-9._:-]`), `action`, `data_class`, `client_ref`, `account_ref`, `content_ref`, `trigger_ref`, `revision_of`, `known_proposal_id`, `producer` (`provider`, `model`, `account`) and `content`. `client_ref`, `account_ref`, `revision_of` and `known_proposal_id` may be `null`; `account_ref` only without an account check. VNX adds `producer.role` with `role_for`, or `null` when no role is known; the role decides nothing. Stdin that is not one JSON object in UTF-8 of at most 1 MiB is `input_invalid` with field `stdin`; so is a double key or a number at any level, also inside `content`. The arguments, the project and stdin are read before the box, so a call with two faults can give `input_invalid` or `project_unknown` while the box is off; from there on the order of the table holds.
- **An offer is tested in the order of the exit table below**, first the codes of any command. **The same key** with the same action, content hash, class, client, account and `revision_of` returns the existing proposal, `repeated: true`. Any difference is `idempotency_conflict`, also when the ledger lost the old values; then the text goes under a new key. A `known_proposal_id` that does not follow from project and key is `input_invalid`.
- **The stdin of `claim`** has exactly `content`; the arguments, the project and stdin are read before the box, as for `offer`. No flag leads to the ledger of the probe.
- **The stdin of `result`** has exactly `claimed`, `read_back`, `observed_account`, `result_ref`, `reason`, each `null` when it does not apply. `executed` needs the first four; a missing read-back or account gives `readback_missing`. `not_started` needs one of its three reasons. `observed` takes the sent mail in `read_back` and records its hash on an `executed` proposal; it changes no state, and on any other proposal it is `transition_refused`. `readback_differs` as `reason` is `input_invalid`: VNX finds a difference itself. `observed_account` and `result_ref` go into the ledger, so one that is no opaque id, or that looks like a secret, is `input_invalid`.
- **How `result` answers.** `--claim` is a whole number from 1 in digits only; the project and stdin are read before the ledger, and the switch is not read, so it also works on `off`. Exit 0 says that the line is written, or that it stood there already, not that the action went well: `unknown` is exit 0 with `ok` `true`, so the caller reads `state`. No flag leads to the ledger of the probe.
- **Repeating.** The same decision, result or resolve again gives `repeated: true` and exit 0. Another one is `already_decided` for `decide`, `already_ended` for the others. The same result has the same claim, state, reason, `differs_in` and `result_ref`, and for `observed` the same final hash. Another `result_ref` on an `executed` proposal may be a second draft, so it is `already_ended`.
- **The same resolve** is the same outcome on a proposal that a `resolved` line ended; another reason or final hash changes nothing, the first line stays. A `dead_letter` of a `result` gives `already_ended`.
- **What `resolve` takes:** a reason of 1 to 500 characters, stored masked, and a final hash, which without a value is `not_readable`; with `dead_letter` there is no hash. Else `input_invalid`.
- **`resolve` ends only what the operator saw.** When the proposal changed after it was shown, the answer is `confirmation_differs` and no `resolved` line is written. Only the moment `state_since` may differ, because the sweep sets it.
- **What `decide` and `withdraw` give, with the gate `operator`.** On `open`, `approve` gives `approved`, and `reject` and `withdraw` give `rejected`; after `content_changed`, `approve` is `transition_refused`. On `approved`, `approve` is repeated, `reject` is `already_decided` and `withdraw` gives `rejected`. On `rejected`, `approve` is `already_decided`, the other two are repeated. On `claimed` and `unknown` all three are `transition_refused`, on the other end states `already_ended`. With the gate `log` or `rule`, `open`, `approved`, `claimed` and `unknown` give `transition_refused` for all three. **`reject` and `withdraw` need a reason**, by the rule of `resolve`. `approve` takes none (`input_invalid`), because its line has no place for it. All three decide only what the operator saw, else `confirmation_differs`. The same `approve` again does not make its time longer; one that lapsed can be given again.
- **An item** has `proposal_id`, `project_id`, `chain_id`, `class`, `action`, `description`, `content_sha256`, `content_ref`, `data_class`, `ts`, `expires_at`, `state`, `state_since`, `reason`, `differs_in`, `decisions` and `command`. The description is the fixed sentence of the register, because a sentence of the producer could hold a client name. The words of the operator stay in the ledger, masked.
- **`decisions`** holds the choices once the item waits for the operator, else it is empty. `unknown`, and a `log` or `rule` proposal that waited too long: `done_by_hand`, `dead_letter`. `open` in `outward`: `approve` (never after `content_changed`), `reject`, `done_by_hand`. `command` is the whole command with the project and without the hash. An item whose choices hold `approve` or `reject` has one line per choice there, `decide` or `resolve`, the same lines as the copy block of its point in the inbox. `resolve` also works before an item waits.
- **`open_total`** is the number of items with a non-empty `decisions`. It is `null` unless every source that is not `off` is `read`. `list` never cuts off, writes nothing, and computes clocks and lease at that moment.
- **A source** has `project_id`, `read` (`read`, `partial`, `unknown` or `off`), `reason`, `mode`, `open_total`, `last_seq` and `last_repair`. A damaged or unreadable ledger is `unknown`, a clock that went back `partial`. A read error never looks like an empty box.
- **How `list` reads (AB-5c).** It needs exactly one of `--project` and `--all`; `--all` is every id in `~/.vnx/projects.json`. A registry that is missing, unreadable or malformed is `project_unknown`; a row counts also when its checkout is gone. A folder in the store with a ledger and without a row is a source on `unknown` with reason `project_unknown` and `mode` `null`. A source on `off` still gives its items, and its `reason` names a ledger that cannot be read. A source on `partial` shows its items without the clocks, with its own `open_total` on `null`. When no source that is not `off` can be read, `ok` is `false` with the code and the exit code of the first one by project id, so that is not always 78; `partial` counts as read here.
- **Every answer carries `contract`, a refusal and an error too:** `{"contract":"vnx-action/1","ok":false,"code":"content_holds_secret","detail":"…","field":"text","pattern":"jwt"}`. No JSON on stdout means that nothing is known; repeat the call. A reader ignores fields that it does not know and shows an unknown `state` as unknown. A new field in an answer keeps the number; one that goes or changes its meaning gives a new number. VNX refuses an unknown field in what it takes in (`input_invalid`). Stops: a consumer that believes that a new field was used.

**Each code has one exit code, for every command:**

| Exit | Codes |
|---|---|
| 0 | done, or the same request again |
| 1 | `lock_timeout`, `write_failed`, `internal_error`: not certain; repeat the call |
| 78 | `ledger_damaged`, `ledger_newer`, `ledger_unreadable`. `list` gives 78 only when no source that is not `off` can be read, with the JSON still on stdout |
| 2, any command | `box_off`, `input_invalid`, `project_unknown`, `register_unreadable`, `clock_went_back`, `proposal_unknown` (for `offer` in the next row), `transition_refused`, `actor_not_operator`, `confirmation_differs` |
| 2, `offer` | `action_unknown`, `action_not_open`, `use_dispatch_door`, `content_invalid`, `attachments_not_allowed`, `content_class_refused`, `content_holds_secret`, `account_rules_unreadable`, `client_unbound`, `account_mismatch`, `idempotency_conflict`, `proposal_unknown`, `revision_refused`, `already_revised` |
| 2, `claim` | the list of decision 6 |
| 2, `result` | `claim_mismatch` (another number, or no claim in the ledger), `claimed_content_differs`, `difference_seen`, `already_ended` |
| 2, `decide`, `withdraw`, `resolve` | `already_decided`, `already_ended`, `content_missing`, `content_file_differs`, `content_unsafe`, `content_not_fully_visible`; `decide` also `register_changed`, `content_class_refused`, `content_holds_secret` |
| 2, `repair` | `nothing_to_repair` |

**What the consumer promises.**

- It stores `proposal_id` before it asks for a claim, and never decides on its own copy of a state.
- **It does not keep the text of a refused proposal, and a test on its own side proves that.** The test offers content that gets `content_class_refused` and content that gets `content_holds_secret`, and then finds the text in no table, file or log of the consumer.
- It writes a content file only for an action that the operator approves, or after `readback_differs`, and removes it after the end state. The folder is `VNX_ACTION_CONTENT_DIR`: mode 0700, files 0600, owned by the operator's user, no symlink, outside every git checkout. Otherwise `content_unsafe`, and nothing is printed.
- It closes each route that sends directly, or takes it through `claim`. VNX cannot see those routes. A text that a person types and sends by hand is outside the box.

**In the inbox** a waiting proposal is one point with bron `besluit`, ref `action:<proposal_id>` and `command` in its copy block. `vnx inbox answer` does not take it. It closes on the state of the proposal: `vervallen` for `expired`, else `beantwoord`; an unreadable ledger is `unknown`, never closed. When a proposal waits again it gets the next `revisie`. A write command opens the point after its line; `sweep` opens a missing one. After its answer a command waits at most 2 seconds for the inbox, `sweep` 10. The operator sees the oldest open proposal there and in `list`. Version 1 has no section in the digest.

**13. Settings.** `VNX_BUSINESS` is the switch per project: `off` (default), `shadow`, `trial`, `on`. It is read only from the approved project row and the default, as in ADR-116 decision 9. No environment variable or global file turns it on, or an agent could. An unknown value or an unreadable store is `off`. `offer` and `claim` read the settings before they wait for the lock and again under it; the second reading counts, so a switch that is turned meanwhile stops the call.

- `off`: `offer`, `claim`, `decide`, `withdraw` and `probe` give `box_off`. `classes`, `list`, `result`, `resolve`, `repair` and `sweep` work, so a claim that is open can still end. `shadow`: everything except a claim. `trial`: a claim only for a `trial` pair. `on`: a claim for every other pair.
- Integers from 1, and hours up to 87,600 (ten years), else the default: `VNX_ACTION_EXPIRY_H` 72, `VNX_ACTION_APPROVAL_TTL_H` 24 (O4), `VNX_ACTION_UNCLAIMED_H` 24, `VNX_ACTION_CLAIM_LEASE_S` 900, `VNX_ACTION_PROBE_MAX_AGE_H` 36. Nobody has measured these. `VNX_ACTION_CONTENT_DIR` is a path; empty gives `content_missing`.

**Turning it on is a milestone, not the result of the last merge.** Each step to `shadow`, `trial` and `on` has its own approval id. Before `on`, T0 shows the operator the evidence for these six. A missing or unreadable piece keeps the box where it is.

1. **The point is visible:** a `probe.noop` proposal opens a point in `vnx inbox`, and it closes on the state of the proposal.
2. **The consumer's executor works through the public contract:** only `offer`, `list`, `claim` and `result`, no reading of our files, and it passes the test vectors of AB-2, read-back included.
3. **The probe ran on its own schedule:** started by the consumer's timer and not by hand, both halves, result `passed` and not `partial`.
4. **One real draft is in a mailbox:** made in `trial`, seen there by the operator, and `executed` on an equal read-back.
5. **One failure stayed visible:** a trial draft that was changed on purpose stood as `unknown` with its difference in the inbox and in `list`, until the operator resolved it.
6. **The sending routes are settled:** the reply route without a hash is gone from the consumer's main branch, and the calendar route is closed or goes through `claim`.

**14. For code nothing changes.** No build here edits `pr_merge.py`, `pre_merge_gate.py` or a `review_*` module. `smart_router.py` only gets extra security paths, which can raise a review class and never lower one.

- **The proof is a replay** of recorded merges and refusals against the baseline and the candidate code. It compares risk class, required seats, size verdict, the verdict per preflight and the refusing gate. It reads the `pr_merged` receipts of the 30 days before the baseline and every `pr_merge_refused` receipt.
- **A needed refusal** is one by `ci`, `review`, `contract_invalid` or `branch_protection`, and one without a gate until somebody has read it. Its input is saved once and given to both versions: check runs, gate records, the ledger up to that moment, the live protection. Comparing a recorded verdict with itself proves nothing. A refusal by `merge` or `door` counts as a case that passed the gates before it. A `ci` refusal with an empty head is a failed look-up and counts there too.
- A needed refusal that cannot be replayed is replaced by a constructed case with the same gate and cause. Each of the nine gates of `PREFLIGHT_ORDER` needs one case that both versions refuse. Replayed, constructed and unreadable are three numbers.
- **`looser`** (refused before and passes now, fewer seats, or a lower class) and **`not_proven`** (a needed case or gate without proof) stop the release. **`stricter`** is named per pull request and the operator accepts it or not. Input that cannot be read is `not_replayable`, never equal.
- The replay proves that it can fail: a run with one rule loosened on purpose must report `looser`. It runs before AB-1a merges and after the last build.

**15. The limits of version 1.**

- At most once per approval, not exactly once. An executor that ignores the claim can act twice, or act without one.
- A message can arrive between claim and action. An executor can place other text than it claimed; the read-back shows that afterwards. One that lies about its read-back is not caught.
- No sending, no invitation, no attachment, no button on a screen or in a chat, no signature, no automatic revision after a rejection, no producer stop, no digest section.
- One damaged line stops the whole project until the operator repairs it, and a repair can make many proposals `unknown`. Looking them up costs time; a freed claim acts twice.

## Open with the operator

- **O3. May an agent put a draft in the mailbox without an approval first, when client and account match?** Assumed: yes. With a no, the class of `mail.draft.place` in decision 2 becomes `outward`, the sentence "Why a draft needs no approval first" goes, `correct_pair` in decision 11 needs an approval inside the probe ledger, and AB-5b moves before AB-6a.
- **O4. How long may an approval of the operator stand?** Assumed: 24 hours. Another answer changes only the default of `VNX_ACTION_APPROVAL_TTL_H` in decision 13.
- **O5. Do all actions for a client never expire, or only answers to a client?** Assumed: all of them. With "only answers", the sentence on `expires_at` under "Two clocks" in decision 5 looks at the action too, and the register row gets a field for it.

## Relation to other ADRs

| ADR | Relation |
|---|---|
| ADR-005 | the ledger line comes first; a correction is a new line. A refusal writes no line here, except `approval_voided`; its exit code stands in `cli_invocations.ndjson` (ADR-075) |
| ADR-007 | no database table, so no composite key. `project_id` is on every line and in the proposal id |
| ADR-061 | the merge door keeps every decision on code |
| ADR-063 | unreadable is never zero: `open_total` is `null`, the source says why |
| ADR-076 | a new ref form `action:<proposal_id>`; a point closes on its source. Its file is not edited |
| ADR-087 | the settings go through the registry |
| ADR-115, ADR-117 | roles, the boundary file, masked output, and only the operator widens. The data classes are those of `content_class.py`, not the message classes of ADR-115 |
| ADR-116 | the example for ledger and switch. A grant never approves a proposal here, and a proposal never uses a grant |

## Build contract

At most 300 changed lines per row, tests included. All rows are `01_code_generation` and get both review seats. Rows that write `scripts/action_cli.py` follow each other. AB-K waits for the keys of SG-1, AB-5a, AB-5c and AB-7a for SG-2 (ADR-116).

| # | Builds | After | Red test first |
|---|---|---|---|
| AB-R1 | `scripts/merge_replay_inputs.py`: refusals classed, input saved | - | a refusal without a gate is left out |
| AB-R2 | `scripts/merge_replay.py`: comparison, constructed cases, loosened run. Exit 0 equal or only `stricter`, 1 error, 3 `looser`, 4 `not_proven` | AB-R1 | a loosened seat rule is not reported |
| AB-1a | `scripts/lib/action_classes.json`, `scripts/lib/action_classes.py`; the prefixes `scripts/lib/action_` and `scripts/action_cli.py` in `smart_router.py` | AB-0, AB-R2 | an unknown value in a row is read as open |
| AB-1b | the CI tests on lowering and on a second list | AB-1a | a lowered class passes |
| AB-2 | `scripts/lib/action_content.py`, the test vectors in `tests/data/action_content_vectors.json` | AB-0 | one changed character gives the same hash |
| AB-K | the settings of decision 13 in `scripts/lib/config_registry.py` | AB-0 | an unknown value reads as `on` |
| AB-P | `scripts/lib/action_output.py`; one public reader of the class signals in `content_class.py` | AB-1a | a failing masker lets text through; `unknown` hides behind `client` |
| AB-3a | `scripts/lib/action_ledger.py`: line form, fold, damage | AB-1a, AB-2 | a step outside the table is read |
| AB-3b | `scripts/lib/action_ledger_write.py`: lock, writer, clock, sweep lines, a stop at every byte | AB-3a, AB-K, AB-P | a stop closes the old one without a successor |
| AB-4 | `scripts/lib/action_accounts.py`, the key in `content_class.py` | AB-P | a client on a foreign account passes |
| AB-5a | `scripts/action_cli.py` with `offer`, `scripts/lib/action_offer.py`, `bin/vnx`, `scripts/lib/vnx_mode.py`, `vnx_cli/commands/action.py`, `docs/EXIT_CODES.md` | AB-1b, AB-3b, AB-4 | an offer of a refused class leaves a line |
| AB-5c | `list` and `classes`: `scripts/lib/action_list.py` | AB-5a | an unreadable ledger shows as zero open |
| AB-3c | `repair` and the lost offer: `scripts/lib/action_repair.py`, `scripts/lib/action_operator.py` | AB-5a | a repair makes a claimed proposal claimable |
| AB-6a | `claim`: `scripts/lib/action_claim.py` | AB-3c, AB-5c | a kill after the claim allows a second one; a `rule` claim after 24 hours is refused |
| AB-6b | `result`: `scripts/lib/action_result.py` | AB-6a | a draft with another recipient ends as `executed` |
| AB-6c | `resolve` and `sweep`: `scripts/lib/action_resolve.py` | AB-6b | `resolve` can choose `executed` |
| AB-7a | the ref form in `operator_queue_ask.py`, `scripts/lib/action_point.py` | AB-6c | an unreadable ledger closes a point |
| AB-8 | `scripts/lib/action_probe.py`, the command of decision 11 | AB-6c | a box that refuses everything passes; the exception works on a real ledger |
| AB-5b | later, with the first real `outward` action: `decide`, `withdraw`, `scripts/lib/action_decide.py` | AB-6c | an agent marker can approve |

These are eighteen builds and AB-5b. Until AB-8 there is no passed probe, so every claim that needs one is refused; the tests of AB-6a write their own probe line in `tmp_path`.

### Ledger lines

After the seven first fields, every line has exactly the fields of its event. `revision_of` is `null` except on `offered`; `proposal_id` is `null` on `repaired` and `probe_result`. Hashes are shortened here. The example follows O3 and O5.

```json
{"proposal_id":"A-92ccdbf7cfcde770","event":"offered","revision_of":null,"seq":41,"schema":"action_proposal/1","project_id":"proj-a","ts":"2027-01-01T09:00:00Z","state":"approved","reason":null,"idempotency_key":"draft-4711","chain_id":"A-92ccdbf7cfcde770","action":"mail.draft.place","class":"internal_consequence","gate":"rule","register_version":1,"register_sha256":"5b1f…","content_schema":"mail/1","content_sha256":"a407cff97d19…","content_ref":"item-88","client_ref":"c-017","account_ref":"mailbox-a","data_class":"client","expires_at":null,"description":"Place a draft in a mailbox","producer":{"role":null,"provider":"claude","model":"opus","account":"vnx"},"trigger_ref":"t-55"}
```

| Event | Fields |
|---|---|
| `approved` | `content_sha256`, `method`, `shown_at`, `approval_expires_at` |
| `rejected` | `content_sha256`, `method`, `shown_at`, `text` (masked) |
| `approval_voided` | `offered_sha256` (the hash of what the executor offered), `observed_account` |
| `claimed` | `content_sha256`, `register_sha256`, `observed_account`, `lease_until` |
| `result` | `claim`, `state`, `reason`, `differs_in`, `readback_sha256`, `observed_account`, `result_ref` |
| `resolved` | `state`, `method`, `text` (masked), `final_sha256` (64 hex or `not_readable`; it decides nothing) |
| `observed` | `claim`, `final_sha256` |
| `expired`, `approval_lapsed`, `lease_passed` | `reason`: `clock_passed`, `approval_lapsed`, `lease_passed` |
| `repaired` | `basis` (`damaged`, `restored`, `clock`), `damaged` (a list of `offset`, `length`, `sha256`), `missing_seq`, `unknown` (ids; their reason is `ledger_repaired`) |
| `probe_result` | the answer of decision 11 without `contract` and `ok`; only in the probe ledger |

### Functions

`now` is an aware UTC `datetime`. Each refusal is `ActionRefused(code)` with a masked message; one table in `action_classes.py` maps codes to exits, and an unknown code is exit 1.

```python
action_classes.load() -> Register                                # .version, .sha256, .actions; register_unreadable
action_content.canonical(content: object) -> bytes               # normalises; content_invalid, attachments_not_allowed
action_content.sha256(content: object) -> str
action_content.differs_in(approved: Mapping, read_back: Mapping) -> tuple[str, ...]
action_output.masked(value: object) -> str                       # never raises; the fixed text on failure
action_output.check_content(row, *, data_class, project_id, project_root, provider, content, boundary) -> str  # the recorded class; the caller loads the boundary once
action_ledger.fold(data: bytes, project_id: str, *, schema="action_proposal/1") -> Fold  # or "action_probe/1"; .proposals, .probe_results, .schema, .last_seq, .last_ts, .damaged, .missing, .lost, .last_repair; the reader names damage, it does not raise
action_ledger.Proposal                                           # also .result_ref of the last `result` line and .final_sha256 of the last `observed` line, else None
action_ledger.waits(proposal, now, unclaimed_h) -> tuple[str, ...]  # the `decisions` of decision 12
action_ledger_write.read(ledger: Path, project_id: str) -> Fold  # under the shared lock; no ledger is an empty picture
action_ledger_write.transact(ledger: Path, project_id: str, build: Callable[[Fold], Sequence[Mapping]], *, now, wrote=None) -> Fold  # a list `wrote` gets the lines of this call
action_accounts.check(project_id, client_ref, account_ref, *, mode) -> None  # the codes of decision 9
action_claim.claim(ledger: Path, project_id, proposal_id, *, content, observed_account, project_root, now, made_up=None) -> Claim  # .claim, .lease_until; `made_up` is the boundary of the probe, on another ledger probe_on_real_ledger
action_result.result(ledger: Path, project_id, proposal_id, *, claim, outcome, data, now) -> Result  # .state, .reason, .differs_in, .repeated; reads no setting
action_resolve.plan(ledger: Path, project_id, proposal_id, *, outcome, now) -> Proposal  # as after a sweep, or the refusal of `resolve`; writes nothing
action_resolve.resolve(ledger: Path, project_id, proposal_id, *, outcome, reason, final_sha256, shown, now) -> Resolved  # .state, .repeated; `shown` is the answer of `plan`
action_resolve.asked(proposal_id, outcome, reason, final_sha256) -> tuple[str, str]  # the reason and hash as `resolve` takes them, or input_invalid; reads no file
action_resolve.sweep(ledger: Path, project_id, *, now) -> Swept  # .expired, .lapsed, .lease_passed: the ids of the lines of this call
action_decide.asked(proposal_id, decision, reason) -> Optional[str]  # the reason as `decide` takes it, or input_invalid; reads no file
action_decide.plan(ledger: Path, project_id, proposal_id, *, decision, now) -> Proposal  # as after a sweep, or the refusal of `decide`; writes nothing
action_decide.screen(proposal, *, decision, folder, project_id, project_root, boundary) -> tuple[str, ...]  # what the operator must see, or the refusal; for `withdraw` a refusal of a file is a line
action_decide.decide(ledger: Path, project_id, proposal_id, *, decision, reason, shown, shown_at, now) -> Decided  # .state, .repeated; `shown` is the answer of `plan`, and `shown_at` is never stored later than the `ts` of the line
action_screen.content(folder, proposal, *, read_back=False) -> dict  # canonical; content_missing, content_unsafe, content_file_differs; input_invalid for the id, and the code of `action_content` for a read-back that is no valid content
action_screen.lines(proposal, approved, read_back) -> tuple[str, ...]  # each value masked, coded and behind `  | `
action_screen.screen(folder, proposal, *, row, project_id, project_root, boundary) -> tuple[str, ...]  # for `resolve`: a refusal is a line with its code, and then no content
action_screen.closing(proposal, outcome) -> tuple[str, ...]       # our own words again, after the content
action_screen.fold(shown, width) -> tuple[str, ...]               # no line wider than `width` cells; each next part starts with `  | `
action_point.standing(project_id, state_dir: Path, now) -> Mapping[str, tuple[Proposal, tuple[str, ...]]]  # as after a sweep, each with its `waits`; ActionRefused when the ledger gives no answer
action_point.open_missing(project_id, *, state_dir: Path, now, wait_s=None) -> tuple[str, ...]  # one inbox point per waiting proposal without an open one, the oldest first; closes nothing; TimeoutError after `wait_s` seconds of waiting for the inbox, all points together
action_probe.newest_good(state_dir: Path, project_id, now, max_age_h) -> Optional[datetime]  # None closes the claims; never raises
action_probe.vnx_half(state_dir: Path, project_id, *, project_root, run_id, now) -> Mapping  # `vnx_half` of decision 11; a refusal means that the run does not exist
action_probe.run(observed, *, project_id, project_root, state_dir: Path, trigger, now) -> Mapping  # one line and the answer of decision 11 without `contract` and `ok`; `observed` is the decoded input or None; observed_invalid
```

### The proof of each goal

All tests use `tmp_path`, a stand-in home, a given `now` and invented content. Each branch that lets something through has a case with the evidence missing, `None`, malformed and unknown, and stays refused.

- **Exact content:** one character changed at each position of every field is refused at `claim`; a read-back that differs in any one field never ends as `executed`.
- **One claim:** twenty processes claim at once and one succeeds. A kill after every write and at every byte of a line, `repair` included: each proposal has an end state or is visibly waiting, and no uncertain claim is free.
- **The right account:** the refusals of AB-4, and 14 passed days in the row of the probe in the consumer project.
- **Privacy:** a fake secret, built at run time, on the success and the error path of each route, and it is in no output and no file.
- **The operator gate** is proven with `probe.noop` in AB-5b, before an `outward` action opens.
- **Code not looser:** the replay with zero `looser` and zero `not_proven`.

## Consequences

- A changed signature template or a new message in the thread asks for a new offer. That is accepted.
- The consumer builds the canonical form, the read-back, the observed half of the probe, an executor and a timer.
- A failed or missed probe closes the claims within 36 hours. Work waits; it is not lost.

## Alternatives refused

- **Only a new kind of inbox point:** the queue drops closed points after 180 days and knows no claim, lease or unknown.
- **A signed document as approval:** it can be copied; a claim cannot.
- **Skipping a damaged line:** it may have been the claim.
