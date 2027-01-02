# ADR-123 - Proof of one process: a new version after a rejection, what steering means, and an approval from the phone

**Status:** Proposed 2026-12-31 (track `process-proof-for-2-0`, PP-0, dispatch `dlv-441fdf862a0a`). Accepted when it merges.
**Date:** 2026-12-31
**Decided by:** the operator approved the plan of the track; its second version, after the plan gate, wins over the first. Where this ADR fills a gap in that plan, the text says "filled in here". What only the operator can decide stands under `Open`.
**Amends:** ADR-118. That file is not edited here.
**Cross-refs:** ADR-005, ADR-006, ADR-007, ADR-063, ADR-087 and ADR-118, see `Relation to other ADRs`; ADR-076 (the inbox), ADR-117 (the content boundary).

**Deterministic or model.** Everything here is deterministic: a state table, counts over ledger lines, byte comparisons and one signature check from a library. A new version is written by the producer, which can be a model; that happens outside VNX. No model judges whether the operator steered: a fixed list of facts does, so the same ledger always gives the same number.

## Context

Version 2.0 is done when one business process has run for fourteen counted days on real work, and for every chain in those days one can find who decided, with which model, on which account and for which reason. ADR-118 leaves three things out on purpose: a new version after a rejection, how often the operator had to steer, and an approval from the phone.

Checked in the code of 2026-12-31 (`02bf60f0d`):

- **Rejecting.** `action_decide.decide` writes `rejected` for `reject` and for `withdraw`. Its fields are fixed in `_FIELDS` of `action_ledger.py`: `content_sha256`, `method`, `shown_at`, `text`. `method` accepts only `terminal`.
- **A successor.** `offer` takes `revision_of`, and `REVISABLE` holds `rejected`, so a producer can already follow up. Nothing tells it that it should.
- **One schema per ledger.** `action_ledger.fold` takes one `schema` and calls a line with a higher number `ledger_newer`. ADR-118 decision 7 says that a new field always gets a new number.
- **Voiding.** `approval_voided` needs the hash of another content (`_conditions`), and `_step` then sets the reason to `content_changed`. It has no place for another reason.
- **The inbox.** `operator_queue_ask.ask` refuses a ref `action:<proposal_id>` from anybody but the box, so today no question of an agent is tied to a chain. A point is closed by the reader of the inbox (`_evaluate`), not by `sweep`.
- **The switch.** `config_store_db.set_config` and `unset_config` write the value and a row in `project_config_audit` in one transaction, so the past of the switch can be read back.
- **Keys.** No code on main holds a key of the operator for the box, and `cryptography` is no dependency in `pyproject.toml`.

## Decision

### A new version after a rejection

**1. The operator says at the rejection what must happen next.** `vnx action decide <id> --decision reject --reason <text>` needs exactly one of `--revise` (make a new version) and `--drop` (stop). Without a choice, or with both, it is `input_invalid` with field `follow_up`. A guess would write text that nobody wants, or lose work. With `approve` either flag is `input_invalid`.

**2. The `rejected` line gets two fields:** `follow_up` (`revise`, `drop` or `null`) and `round` (the number of `offered` lines in the chain up to that moment, the first one included). The state stays `rejected`; there is no new state.

- The first proposal of a chain is round 1, its first revision round 2. The reader counts `round` itself and refuses a line with another number, so the limit cannot be talked around.
- Every successor counts, also one that replaced an open proposal without a rejection. Counting only the ones after a rejection would need a second count beside the ledger.
- **`null` is written by `withdraw` only** (filled in here, see Q2). Taking something back is not an answer to the question of decision 1.
- **`drop` means stop** (filled in here): a successor of such a proposal is `revision_refused`. New work on the same subject is a new chain.

**3. The operator can still stop a revision that was asked for** (filled in here). `reject --drop` on a proposal that is `rejected` with `revise` and has no successor writes a second `rejected` line, with `drop` and the same `round`. Otherwise a revision that never comes would wait for ever, and ADR-118 gives every waiting thing a way out. The same choice again is `repeated`; every other change of the choice is `already_decided`.

**4. `vnx action revisions --project <p> --provider <provider> --json` tells the producer what to redo.** It lists each chain whose last proposal is `rejected` with `revise` and has no successor. It writes nothing, and works with the box on `off`, like `list`.

- An item has `chain_id`, `proposal_id`, `round`, `action`, `data_class`, `content_ref`, `trigger_ref`, `rejected_at`, `due_at`, `text` and `text_withheld`.
- `text` holds the words of the operator, masked as the ledger holds them. Before they are printed the command asks what `offer` asks: may this provider have them (`content_class.work_refusal`, and for class `client` the rule of `action_output.check_content`). With a no, `text` is `null` and `text_withheld` is `content_class_refused`. The other items are still shown, so one chain does not hide the rest (filled in here).
- `--provider` is the caller's own statement, as `producer.provider` is in an offer.
- The producer then writes and offers with `revision_of`. That path exists. VNX runs no model.

**5. At most two revisions.** `VNX_ACTION_REVISION_ROUNDS` has start value 2. When `round - 1` is not below it, a rejection with `--revise` is refused as `revision_limit` and writes nothing. The operator then chooses `--drop` or ends the open proposal with `resolve --outcome done_by_hand`. A text that is wrong three times needs a person, not a fourth try.

**6. `escalated` is a mark in the report and no state.** A chain is `escalated` when its last proposal ended as `rejected` with `drop`, or as `done_by_hand`, in a round where `revision_limit` would apply. It is computed with the limit of the moment of reading (filled in here: a third field on the line would only repeat a setting).

**7. A revision that does not come is one point in the inbox.** `sweep` opens it `VNX_ACTION_REVISION_DUE_H` hours after the rejection (start value 24). Its ref is `revision:<proposal_id>`, its copy block is the command of decision 3, and it holds no words of the rejection. It closes on the ledger: when the successor stands there, or the `drop`. The reader of the inbox does the closing, as for `action:`, because a point there closes only on the state of its source (ADR-076). A successor closes it as `vervallen`, because the question no longer matters, and the `drop` closes it as `beantwoord` (filled in here). A longer `VNX_ACTION_REVISION_DUE_H` closes no point that is open already (filled in here).

### What a chain is

**8. A chain is all proposals with one `chain_id`.** It starts at its first `offered` line. It has ended when its last proposal is `executed`, `done_by_hand`, `dead_letter`, `expired`, or `rejected` without `revise`. A chain that waits for a revision has not ended. A later successor opens an `expired`, `dead_letter` or withdrawn chain again; the report tells how it stands at the moment of reading.

**9. A chain must give four answers, for each of its proposals.** Each is `present` or `missing`.

| Answer | Where it stands |
|---|---|
| who decided | gate `operator`: `method`, and `key_id` for a passkey, on the `approved`, `rejected` or `resolved` line. Gate `log` or `rule`: `class`, `gate` and `register_sha256` on the `offered` line. `expired`: the clock, or the successor that replaced it |
| which model | `producer.provider` and `producer.model` on the `offered` line |
| which account | `producer.account` on the `offered` line |
| for which reason | `trigger_ref` on the `offered` line |

- A field that is `null` because the ledger lost the offer is `missing`. So is every value that the reader does not know.
- **What came before the offer stays in the table of the consumer project.** The row behind `trigger_ref` must say who decided there (a rule with its id, or a model), the exact model and the account. VNX cannot read that table, so the consumer proves it in its daily check (decision 13).

### What steering means

**10. A chain is steered when at least one of these stands in a ledger, and nothing else counts:**

- a `rejected` line with `revise`;
- a `resolved` line with `done_by_hand` and a `final_sha256` that is another hash than the offered one;
- a question of an agent about this chain in the inbox. `vnx inbox ask` gets `--action <proposal_id>`, which puts the field `about` on the `opened` line (filled in here: the ref `action:` is closed to agents). A question without it cannot be counted, so the producer must use it.

**Not steering:** an approval, a `drop`, a withdrawal, an expiry, and a proposal that was replaced. Each has its own number, because an expiry can hide a "no".

**Not known** (filled in here): `done_by_hand` with `not_readable`, a `rejected` line of schema `/1`, and every chain without a steering fact while the inbox cannot be read. Such a chain has `steered: null` and is counted as `steered_unknown`, never as not steered (ADR-063).

**11. The share is steered chains divided by all chains that started in the period,** also the rejected, expired and open ones. Leaving those out would make a bad week look good. Fewer than 30 chains give the numbers and `share_reason: too_few`; with `steered_unknown` above zero it is `steered_unknown`. In both cases `share` is `null`.

**12. A day is a UTC date, as in ADR-118 decision 11.** The chains of a day are those that started on it. A day is one of three:

- `counted`: the process ran, at least one item came in, and nothing below applies;
- `quiet`: the process ran, nothing came in, and nothing below applies;
- `broken`: at least one of these reasons applies. All that apply are given.

| Reason | When |
|---|---|
| `box_off` | `VNX_BUSINESS` was not `on` for the whole day, by `project_config_audit`. `shadow` and `trial` count as not on |
| `box_unknown` | that past could not be read (filled in here) |
| `ledger_unreadable` | the day lies in a stretch from the last good line before a `repaired` line up to that line (after `--clock` in either order) |
| `probe_unreadable` | the same for the ledger of the probe; when that is damaged now, every day from its last good line on; when it cannot be opened, every day |
| `check_missing` | no daily check of the consumer for this day |
| `check_failed` | the check names items without a complete row |
| `items_unexplained` | `items_in` is not `items_offered` + `items_incomplete` + `items_no_action`, so an item is gone or counted twice, or the line is from before `items_no_action` and the number is unknown (added 2027-01-02) |
| `process_not_run` | the check says that the process did not run (filled in here: such a day is neither counted nor quiet) |
| `answer_missing` | a chain of this day has ended and misses one of the four answers |

Yesterday is `pending` while its check can still come, and today always is. A pending day is not judged.

**13. The daily check is one line in the same ledger.** `vnx action proof-check --project <p> --json` reads one object on stdin with exactly `day`, `ran`, `items_in`, `items_offered`, `items_incomplete` and `items_no_action`: a date, a boolean and four whole numbers from 0. The last three cannot be above `items_in`. `items_no_action` counts the items that the process judged to need nothing (added 2027-01-02).

- `day` must be yesterday in UTC, else `day_not_open` (filled in here). A check for last week would be a way to repair the past.
- VNX adds `box` (`on`, `not_on` or `unknown`), read from `project_config_audit` at that moment, so that the report does not depend on the history of a setting.
- The line is `day_checked` in `action_proposals.ndjson` (filled in here). A file of its own would need its own lock, repair and damage rules. While that ledger is damaged no check can be written, so the day breaks by itself.
- The same check again is `repeated`. Another one for the same day is `already_checked`: the first stands, or somebody could run it until it is good.
- It works with the box on `off`. `action_content.parse` refuses every number, so this command has its own strict reader.

**14. The run is the longest row of days up to now without `broken`.** A `quiet` day keeps the row alive and does not count toward the fourteen, because fourteen days with nothing to do prove nothing. The row goes back from the newest day that is not `pending`, and does not depend on the period that was asked for.

- **A broken day starts the count again.** The operator can decide otherwise for one day with `vnx action proof-accept --project <p> --day <date> --reason <text>`, at a terminal, with the check of ADR-118 decision 8. That writes `day_accepted`. A day that is not broken gives `day_not_broken`. The day stays `broken` in the report with that decision beside it. It no longer ends the row, and it does not count (filled in here).
- **Only what the screen showed is accepted** (filled in here). The day is judged again under the lock, and with other reasons it is `confirmation_differs`. A day that was accepted already is `repeated`, also with another reason: the first one stands.

**15. `vnx action proof --project <p> --from <date> --to <date> --json` computes all this.** Both dates count. It writes nothing, uses no model and asks nobody.

- It reads three ledgers: the proposals, the probe and the inbox. The plan said "the ledger and nothing else", but the days need the second and the questions the third. The only setting it reads is `VNX_ACTION_REVISION_ROUNDS`, for `escalated`.
- **Per chain:** `chain_id`, `started_at`, `steered`, `steered_by`, `rounds`, `state`, `escalated`, `open_to_decision_s` and `answers`. **Totals:** `chains`, `steered`, `steered_unknown`, `share`, `share_reason`, `approved_by_method`, `approved_fast`, `dropped`, `withdrawn`, `expired`, `replaced`, `changed_after_execution`. Then `days`, `run` and `line`.
- `approved_fast` counts approvals within ten seconds after the proposal became `open`. It is shown as a number and is no verdict.
- When the ledger of the proposals cannot be read, there is no report: the code and exit 78 of ADR-118. The report never gives a zero for something it could not read.

**16. The overview gets one line,** with only the days of the run: `Proof: day 6 of 14, 71 chains, 9 steered, 0 broken`. `broken` counts the accepted days in it. It stands in `line` of `proof`, and as `proof` on the source in `vnx action list`; `null` there until the first daily check.

### An approval from the phone

**17. The proof is a passkey signature that VNX checks on the Mac.** The page of the consumer shows the text and asks the phone for a signature. A job on the Mac fetches it and gives it to `vnx action decide <id> --project <p> --signed - --json` on stdin. VNX opens no connection. A server that only passes the answer on cannot make one, because it does not have the private key. From the phone the operator can only approve, or reject with `revise` or `drop`.

**18. What is signed, byte for byte.** The canonical list of ADR-118 decision 8 (`Room for a signature`), with its places filled like this:

| Place | Value |
|---|---|
| 1 | the project id |
| 2 | the proposal id |
| 3 | `content_sha256`, 64 hex in lower case |
| 4 | the action, as in the register |
| 5 | `approve`, `reject_revise` or `reject_drop` (filled in here: without the choice in it, a server could turn `revise` into `drop`) |
| 6 | the end of the signature, `YYYY-MM-DDTHH:MM:SSZ` in UTC |

The list is JSON with separators `,` and `:` without spaces, UTF-8 without ASCII escaping, no newline. The **challenge** is the 32 bytes of its sha256. The browser puts it, as base64url without padding, in its own JSON (`clientDataJSON`). The phone signs `authenticatorData` followed by the 32 bytes of the sha256 of that JSON. The signature is ES256: ECDSA on P-256 with SHA-256, in DER form.

**Test vector.** The content `{"content_schema":"noop/1","note":"Hello"}` has a sha256 that starts with `19d2de45bf86`. The list `["proj-a","A-92ccdbf7cfcde770","<that hash>","probe.noop","approve","2027-01-14T06:10:00Z"]` gives a challenge that starts with `6b88c1adeb48`, and in base64url with `a4jBretIpo`. With `proj-b` in place 1 it starts with `b0d44587984b`.

**The object on stdin** has exactly `decision` (a word of place 5), `content_sha256`, `expires_at`, `credential_id`, `authenticator_data`, `client_data_json`, `signature` and `reason` (`null` with `approve`, else the rule of `resolve`). The four in the middle are base64url without padding. `--decision` next to `--signed` is `input_invalid`.

**19. Every check has its own reason, and the first that fails is the answer.** Nothing is written to the proposal then.

| # | Check | Code |
|---|---|---|
| 1 | the library is installed | `phone_approval_unavailable` |
| 2 | the arguments, the project, stdin, the switch | those of ADR-118 |
| 3 | the list of keys can be read | `keys_unreadable`, `keys_newer`, `keys_damaged` |
| 4 | the key is enrolled, and not withdrawn | `key_unknown`, `key_withdrawn` |
| 5 | the ledger can be read, the proposal exists | those of ADR-118 |
| 6 | the hash is that of the live proposal | `signed_content_differs` |
| 7 | `authenticatorData` is exactly 37 bytes, without the flags for a new key (0x40) and extensions (0x80) | `authenticator_data_invalid` |
| 8 | its first 32 bytes are the sha256 of the enrolled site name | `site_differs` |
| 9 | the flags say present (0x01) and verified by face, finger or code (0x04) | `user_not_present`, `user_not_verified` |
| 10 | the browser's JSON is one object in UTF-8 without double keys; fields that VNX does not know are passed over, because browsers add them | `client_data_invalid` |
| 11 | its `type` is `webauthn.get` | `signature_wrong_type` |
| 12 | its `origin` is exactly the enrolled one, and `crossOrigin` is absent or `false` | `origin_differs` |
| 13 | its `challenge` is the one that VNX computes itself | `challenge_differs` |
| 14 | the signature fits the enrolled key | `signature_invalid` |
| 15 | the state allows it; the same decision again is `repeated` and exit 0 | those of `decide` |
| 16 | this challenge was not used before | `signature_used` |
| 17 | the counter went up, or it is 0 now and was 0 before, as phones give | `counter_went_back` |
| 18 | the end has not passed, and lies at most 600 s ahead | `signature_expired`, `signature_end_too_far` |
| 19 | what the terminal checks: `revision_limit`, the content file, the register, the content rule, secrets, a masked place | those of `decide` |

- Row 15 comes before 16 to 18, so a job that lost the answer can ask again safely.
- Row 19 uses `action_decide.screen` and drops its lines. So the phone never passes what the terminal refuses, and the consumer must have written the content file (filled in here).
- Only functions of the library are used. No cryptography of our own, and no CBOR is read.
- **Without the library the phone is off** and the terminal works on. No weaker form takes its place.

**20. What the ledger holds.** The `approved` or `rejected` line has `method: passkey` and `key_id`, and `shown_at` is `null`: only the page knows that moment, and VNX does not write down what it did not see (filled in here). No key and no signature material stands in the ledger or in a log. The list of keys holds the public key, the challenge and the counter, and never a signature.

**21. The keys are events in `~/.vnx/operator_keys.ndjson`:** mode 0600, append-only, one lock file beside it, flushed to disk before a command reports success. The state of a key is the fold over the lines. There is no edit and no delete. The file has the line rules of ADR-118 decision 1: `seq` from 1 without a gap, and a line counts only with its newline.

| Event | Fields after `seq`, `schema` (`operator_keys/1`), `event`, `ts` |
|---|---|
| `enrolled` | `key_id`, `credential_id`, `public_key` (SPKI, base64url), `alg` (-7), `site`, `origin` |
| `used` | `key_id`, `challenge` (64 hex), `counter` |
| `withdrawn` | `key_id` |
| `repaired` | `damaged` (a list of `offset`, `length`, `sha256`), `missing_seq` |

- `key_id` is `K-` plus the first 16 hex of the sha256 over the SPKI bytes. It is also the fingerprint. A withdrawn key cannot be enrolled again: `key_withdrawn`.
- **`used` is filled in here.** The plan names two events, but the counter and "not used before" need a memory, and the plan keeps both out of the ledger of the proposals. `used` is written before the approval. A stop between the two costs a signature and never gives a second approval.
- **`repaired` is filled in here too:** the plan has a repair and no line for it.

**22. A damaged list closes the door.** A torn last line, a gap in the numbers, or a line or event that the reader does not know makes the whole list damaged: `keys_damaged` for every key. So a withdrawal that broke off can never leave a key that works. `vnx action key repair`, at the terminal, removes nothing. It names the damage as `repaired`, **and after it no earlier key works**, because the lost line may have been a withdrawal. The operator enrols again, with a new passkey. A list with a higher schema number is `keys_newer`, and `repair` refuses it.

**23. Two locks, always in the same order: first the list of keys, then the ledger of a project.** Each lock waits at most 10 s, else `lock_timeout`.

- `decide --signed` holds both until the approval line is on disk. A withdrawal that reported success therefore comes before every later approval.
- `key withdraw` and `key repair` hold the first lock while they go through the ledgers one by one.
- **`claim` asks the list as well when the approval has `method: passkey`** (filled in here): a key that is not enrolled now is `key_withdrawn`, and an unreadable list gives its own code. Otherwise a stop between the withdrawal and its voiding would leave an approval that can still be claimed. `claim` reads the proposal first to learn the method. When the method changed before it held the ledger, it gives `lock_timeout` and the caller repeats. An approval at the terminal never waits for the list.

**24. Withdrawing a key voids what it approved and nobody has claimed yet.** `vnx action key withdraw <key_id>`, at the terminal, writes `withdrawn` first. Then it goes through every project of the registry, and every folder with a ledger outside it, and writes `approval_voided` with reason `key_withdrawn`.

- Voided means what ADR-118 says: the proposal is `open` again and that text cannot be approved again. The operator rejects it with `--revise` for a new offer, or with `--drop`.
- What is claimed or executed stays. The answer names the ids: `voided`, `kept`, and `not_checked` for a project whose ledger could not be read, with its code. Those approvals cannot be claimed either, by decision 23.
- The same command again is `repeated` and finishes the voiding. It works with the box on `off`.

**25. Enrolling happens once per phone, at a terminal on the Mac.** `vnx action key enroll --from <file>` reads one object with exactly `credential_id`, `public_key`, `alg`, `site` and `origin`. The page gets the public key in its standard form from the browser (`getPublicKey()`). Only a P-256 key with `alg` -7 is accepted, else `key_invalid`. The terminal shows the site, the origin and the fingerprint. The operator compares the fingerprint with the one on the phone and types it whole. This also needs the library, to check that the key is a real point on the curve (filled in here).

**26. Two lists of keys, on purpose.** The list for merges and unlocks holds SSH keys and comes through a pull request. This one holds passkeys for one act. A key in one counts for nothing in the other, so neither track waits for the other.

### What it does not prove

**27. These limits are accepted, and nobody may claim more:**

- **The page can show another text than the one that is signed.** The consumer serves it. A server that is taken over could show text A and ask a signature over text B. The hash protects what is executed, not what was shown. The read-back shows the difference afterwards.
- **Enrolling trusts that page once.** The fingerprint on the phone is shown by the same page, so the comparison finds a mix-up and a change on the way, and not a server that lies on both sides. Enrol when nobody doubts the page.
- **No attestation is checked.** VNX does not know the maker of the phone, or whether the key was copied to another device of the same account. We trust the operator at the terminal.
- **The moment of signing is not known.** The signature holds an end and no start. A dishonest page could ask a signature with an end next week and send it then. It would still be for that exact text, once, and only while the proposal is open.
- **The words with a rejection travel through the server and are not signed.** It can read them and change them. The choice between `revise` and `drop` is signed.
- **A process on the Mac with the rights of the operator can add a key or a line itself.** That is the limit of ADR-118 decision 8, and a phone does not move it.
- **The four answers are what the producer stated.** VNX sees that a model and an account are named, not that they are true.

### The terminal stays

**28. `repair`, `resolve`, `withdraw`, `proof-accept` and everything about keys stay in the terminal.** They change what the box believes, or who may decide.

**29. There are two ways to approve, for two reasons.** The terminal reads the text on the Mac, without the server of the consumer in between: it shows most, and it is the way back when the page is down. The phone is for daily use. Both write the same line with their own `method`, and the report counts them apart.

- After the fourteen days the T0 proposes one of two, with that count beside it: switch terminal approval off for this action, or keep it as the way back.
- **A button in a chat app is not built, now or later.** It proves that a server says that somebody tapped. With it goes every plan in which the word of a server counts as an approval. A chat app may ring the bell, with a link and no content.

## Open

These four give the operator another promise, so they are not chosen here. "Until then" is what the code does without an answer.

- **Q1. How long does an approval from the phone stand?** ADR-118 calls place 6 `approval_expires_at`, the end of the approval. The plan calls it the end of the signature, ten minutes at most. Either the approval ends with the signature, or it stands `VNX_ACTION_APPROVAL_TTL_H` as at the terminal. The signed bytes are the same; only the `approval_expires_at` that VNX writes differs. **PP-5 waits for this.**
- **Q2. Must `withdraw` ask for `--revise` or `--drop` too?** Until then it asks nothing, writes `null`, and a successor stays possible as today.
- **Q3. Does a day with a failed or missing probe break the run?** The plan names only a probe that cannot be read. Until then the day shows its probe result (`passed`, `partial`, `failed` or `none`) and is not broken by it.
- **Q4. Is it steering when the operator edits a draft after it was placed?** The ledger has it as `observed` with another hash, and the plan does not name it. Until then it is `changed_after_execution` and not steering. For drafts this can make the share look better than it is.

## Old lines and old engines

**No old line changes. The schema number of both ledgers goes up once, to `action_proposal/2` and `action_probe/2`,** and PP-1 defines every new form below at once, so that no later part needs a third number.

- **A new reader** judges each line by the form of its own number, so one file can hold both. It writes only `/2`.
- **A `rejected` line of `/1`** has no `follow_up` and no `round`. It reads as "no choice known": it is never in `revisions`, gets no point, does allow a successor as today, and makes the chain `steered_unknown`. It is never read as `drop` or as `revise`. `--revise` or `--drop` on it is `already_decided`.
- **An older engine** finds the higher number, calls the ledger `ledger_newer` with exit 78, and writes nothing. That is the rule of ADR-118 decision 7. Every installation that reads a ledger therefore needs PP-1 before the first new line in it.
- A `/1` line with a new field, or a `/2` line without one, is damage. One exception (added 2027-01-02): a `day_checked` line without `items_no_action` is from before that field. It is readable, the number is unknown, and its day is `broken` with `items_unexplained`.

## Relation to other ADRs

| ADR | What this ADR adds |
|---|---|
| ADR-005 | nothing changes in the rule. `operator_keys.ndjson` is one more append-only ledger, and its line comes before the effect |
| ADR-006 | nothing changes. An approval here never promotes or starts a dispatch |
| ADR-007 | nothing here adds or changes a database table. The new fields stand on lines that carry `project_id`. The list of keys belongs to a person on one machine and has none; the binding to a project is in the signed bytes, so a signature for one project is refused in another |
| ADR-063 | three more places where unknown is not zero: `steered_unknown`, `share: null` and `not_checked` |
| ADR-087 | two keys in the registry, read from the approved project row or the default, as `action_settings.read` does |
| ADR-118 | decision 1: the ledger also holds the daily checks. Decision 5: the step of decision 3, and `drop` ends the chain. Decision 6: `claim` asks the list of keys. Decision 8: `method: passkey`. Decision 12: new commands, codes and a ref form. Decision 15: a signature and the asking for a revision are no longer outside. The rest stands |

## Build contract

Every part gets its tests in `tests/`, with `tmp_path`, a given `now` and invented content. Each branch that lets something through has a case with the evidence missing, `None`, malformed and unknown, and stays refused.

| Part | Files it owns | After | Must be shown |
|---|---|---|---|
| PP-1. Choice and round | the forms of `/2` in `action_ledger.py`, `action_ledger_write.py`; `action_decide.py`; the check on `drop` in `action_offer.py`; the voided line in `action_claim.py`; the copy command in `action_list.py`; `VNX_ACTION_REVISION_ROUNDS` in `action_settings.py` and `config_registry.py`; its codes in `action_classes.py` | PP-0 | a mixed file folds, and an old one byte for byte as before; no choice is refused; the third `--revise` is `revision_limit`; a successor of `drop` is refused |
| PP-2. Asking for a revision | `scripts/lib/action_revisions.py`; `action_point.py`; `may_have` in `action_output.py`; the ref `revision:` in `operator_queue_ask.py`; `VNX_ACTION_REVISION_DUE_H` | PP-1 | a provider that may not have the words does not get them, on any path; one point per revision, also after two sweeps; an unreadable ledger closes no point |
| PP-3. The report | `scripts/lib/action_proof.py`; `proof` on the source in `action_list.py`; `--action` in `scripts/inbox_cli.py` and `operator_queue_ask.py` | PP-2 | each reason of decision 12 alone breaks a day; 29 chains give no share; an unreadable inbox never gives "not steered"; two runs over the same files give the same bytes |
| PP-4. The keys | `scripts/lib/action_keys.py`; the extra `phone-approval` with `cryptography` in `pyproject.toml`; the question of `claim` in `action_claim.py` | PP-1 and the check below | a stop after each write of enrolling and withdrawing, and then no approval passes; an approved proposal that nobody claimed is not claimable after the withdrawal; without the extra the fixed code |
| PP-5. The signed decision | `scripts/lib/action_signed.py`; `--signed` in `action_decide.py` | PP-3, PP-4, the answer to Q1 | each row of decision 19 alone; the recorded real signature as a fixed case; two projects with the same content; withdrawal and approval at the same moment, in both orders; a valid signature of the unlock list is refused; the terminal works without the extra; a search of every file the run wrote finds no key or signature outside the list of keys |
| PP-6. The run | one document in `docs/investigations/` | PP-5 and the work of the consumer project | before day 1: the box `on` for this action, four answers in each offer, one revision and one phone approval on real work, three daily checks in a row |

**Order:** PP-1, PP-2, PP-3, PP-4, PP-5, PP-6. All but PP-6 also write `scripts/action_cli.py`, so they follow each other. When the check for PP-4 is late, PP-1 to PP-3 do not wait.

**The check that can stop PP-4:** one real enrolment and one real signature from the operator's phone, verified by a throwaway script of the T0. When `getPublicKey()` gives nothing there, PP-4 and PP-5 stop and go back to the plan.

**What the consumer project builds,** and is not built here: a complete row for each step before the offer; the offer with those values; the daily check; the page and the job of decision 17; a writer that reads `revisions`.

### Functions

`now` is an aware UTC `datetime`. Each refusal is `ActionRefused(code)`.

```python
action_ledger.Fold.lines                                         # PP-1: every good line in order, read-only
action_ledger.Proposal                                           # PP-1: also .follow_up, .round, .method, .key_id, each None when the lines do not say
action_decide.asked(proposal_id, decision, reason, follow_up) -> Optional[str]                                        # PP-1
action_decide.decide(ledger, project_id, proposal_id, *, decision, reason, follow_up, shown, shown_at, now) -> Decided  # PP-1
action_output.may_have(provider, *, text, data_class, project_id, project_root, boundary) -> bool                     # PP-2: False on every doubt
action_revisions.waiting(project_id, state_dir: Path, now) -> tuple[Revision, ...]                                    # PP-2: oldest first; no text judged yet
action_revisions.answer(project_id, *, state_dir: Path, project_root: Path, provider, boundary, now) -> Mapping       # PP-2
action_proof.check(data, *, project_id, state_dir: Path, now) -> bool                                                 # PP-3: True when repeated
action_proof.accept(project_id, *, state_dir: Path, day, reason, shown, now) -> bool                                  # PP-3: True when repeated; `shown`: the reasons on the screen
action_proof.report(project_id, *, state_dir: Path, first, last, now) -> Mapping                                      # PP-3: the answer without `contract` and `ok`
action_proof.line(project_id, *, state_dir: Path, now) -> Optional[str]                                               # PP-3: decision 16
action_keys.held(path: Path, *, shared: bool) -> ContextManager[Keys]                                                 # PP-4: the first lock
action_keys.Keys.by_id(key_id) -> Key                             # PP-4: or keys_*, key_unknown, key_withdrawn
action_keys.Keys.by_credential(credential_id) -> Key             # PP-4: the same codes
action_keys.enroll(path, data, *, now) -> str                                                                         # PP-4: the key_id
action_keys.withdraw(path, key_id, *, now) -> Withdrawn                                                               # PP-4: .voided, .kept, .not_checked, .repeated
action_keys.repair(path, *, now) -> tuple[str, ...]                                                                   # PP-4: the keys that no longer work
action_signed.challenge(project_id, proposal_id, content_sha256, action, decision, expires_at) -> bytes               # PP-5
action_signed.decide(ledger, project_id, proposal_id, data, *, keys: Path, project_root: Path, now) -> Decided        # PP-5: decision 19
```

The terminal check, the question and the printing stay in `action_cli.py`, as for `decide`.

### Fields of schema `/2`

All other events keep their fields. `day_checked` and `day_accepted` have `proposal_id: null`; they are about no proposal, so a damaged one makes none `unknown`.

| Event | Field | Type and allowed values |
|---|---|---|
| `approved`, `rejected` | `method` | `terminal` or `passkey` |
| | `key_id` | `K-` and 16 hex with `passkey`, else `null` |
| | `shown_at` | a time with `terminal`, `null` with `passkey` |
| `rejected` | `follow_up` | `revise`, `drop` or `null` |
| | `round` | a whole number from 1, equal to the count of the reader |
| `approval_voided` | `reason` | `content_changed` or `key_withdrawn` |
| | `offered_sha256` | another hash with `content_changed`, `null` with `key_withdrawn` |
| `day_checked` | `day`, `ran`, `box` | a date; a boolean; `on`, `not_on` or `unknown` |
| | `items_in`, `items_offered`, `items_incomplete`, `items_no_action` | whole numbers from 0 |
| `day_accepted` | `day`, `method`, `text` | a date; `terminal`; the reason, masked |

### Settings and codes

| Key | Start value | Allowed | Approval |
|---|---|---|---|
| `VNX_ACTION_REVISION_ROUNDS` | 2 | a whole number from 1, else 2 | yes |
| `VNX_ACTION_REVISION_DUE_H` | 24 | whole hours from 1 to 87,600, else 24 | yes |

The fourteen days, the 30 chains, the ten seconds and the 600 seconds are constants. Changing what counts as proof is a change of this ADR and not of a setting.

New codes in `action_classes.EXIT_CODES`: exit 78 for `keys_unreadable`, `keys_newer` and `keys_damaged`; exit 2 for `revision_limit`, `day_not_open`, `day_not_broken`, `already_checked`, `key_invalid` and every other new code of decision 19. `claim` on a proposal that was voided by a withdrawal gives `key_withdrawn`, not `content_changed`.

## Consequences

- A rejection costs the operator one more choice. That is the price of not guessing.
- The producer must poll `revisions`. VNX does not start it.
- A withdrawn key costs a new offer for each open approval it gave. A repair of the list costs a new enrolment of every phone. Both are rare, and both err on the closed side.
- One forgotten daily check starts the fourteen days again, unless the operator accepts that day.
- `VNX_BUSINESS` holds for a whole project, so a day in `trial` for another action breaks this run too.
- `cryptography` comes in as an optional extra. The basic installation gets no new dependency.

**The way back, per part:**

| Part | Way back |
|---|---|
| PP-1 | **no plain revert** once a `/2` line stands in a ledger: older code then stops with `ledger_newer`. The reader of `/2` stays, and only the question for a choice goes, with `null` on the line |
| PP-2, PP-3 | revert. An open `revision:` point then reads as `unknown` until it is closed by a new version; no approval depends on it |
| PP-4 | withdraw every key, then revert. The list stays as a trail |
| PP-5 | withdraw the keys, or remove the extra. Approve at the terminal |
| PP-6 | nothing to undo: the run is a reading |

## Alternatives refused

- **A new state `revision_requested`:** every reader of the state table would have to learn it, and `rejected` with one field says the same.
- **VNX writes the new version itself:** it would need a model, the content and a key, and the box holds none of them.
- **A model that judges whether the operator steered:** the number would change with the model, and 2.0 rests on it.
- **A share over finished chains only:** an expired chain can hide a "no".
- **Counting calendar days:** a process that had nothing to do would pass.
- **A button in a chat app, also for public content:** two kinds of proof for one act make the weaker one the rule, and client text would pass through the chat company.
- **Reading the raw attestation at enrolment:** it needs CBOR and COSE, and proves the maker of the phone, which nobody here asks.
- **One list for passkeys and unlock keys:** a key for a mail could then open a merge.
