# ADR-135 - Every learning proposal is adopted, rejected or expires, and nothing undecided reaches a prompt

**Status:** Proposed 2027-01-02 (track `state-and-learning-are-true`, A4, dispatch `fix-20270102-adr-learning-life`). Accepted when it merges.
**Date:** 2027-01-02
**Extends:** ADR-065 (states, decision record, `pattern_activation`) to every kind of proposal. It changes three rules there: a row from before the activation no longer always passes (decision 5 and 6), the queue moves from a file to a table (decision 4), and the nightly run may finish a decision that a person made (decision 3 and 5).
**Cross-refs:** ADR-005 (append-only ledger), ADR-007 (keys over `project_id`), ADR-063 (unknown is never zero), ADR-068 (approval bound to a change), ADR-069 (the A/B window that measures the effect of injection), ADR-072 (identity apart from text), ADR-076 (operator inbox), ADR-087 (configuration), ADR-134 (the learning route is measured).

**Deterministic or model.** All of this ADR is deterministic: identity, states, order, cap, expiry, stop and counts. One model stays where it is: the nightly analysis that writes a suggestion, because reading a session asks for judgment. It proposes and decides nothing. Whether two texts are the same finding could be asked of a model too. Word overlap is used instead, because its result can be repeated and a person sees the group before anything happens.

## Context

Counted read-only on 2 January 2027 with `scripts/analysis/state_truth_audit.py`, in the largest of five stores:

| Route | Captured | Proposed | Decided | Used | Effect |
|---|---|---|---|---|---|
| suggestions | 8,978 | 3,867 | 0 | - | - |
| rules | 20, newest June 2026 | no file | no file | no row | not measured |
| patterns | 112, newest June 2026 | 5,628 offers | - | 263, newest 5 November 2026 | 5,745 events |

Checked in the code of the same day:

- **Nothing ends.** `runner.py::_store_suggestions` inserts a new row per finding. No code changes its `status` from `new`.
- **The copy goes around the decision.** `intelligence_bridge.py::_bridge_improvement_suggestions` writes critical and high suggestions of an open origin to `antipatterns`. `failure_prevention.py::_query_antipatterns` offers them, most severe first, and asks for no decision.
- **The evidence is inflated.** The bridge runs once per analysed session and reads every `new` suggestion again. Each run adds one to `occurrence_count` and renews `last_seen`. So "newest last night" says that the bridge ran, and the count is no number of findings.
- **Rules go around it too.** `pattern_activation.py::injectable_clause` lets every row pass whose source is not `learning_loop`. ADR-065 chose that for the 20 old rules. The table shows no activation, yet they can be in a prompt.
- **An approval activates nothing by default.** `ingest_approved_rules` returns at once unless `VNX_LEARNING_LOOP_PERSIST=1`.
- **Rows vanish without a record.** `pattern_extractor.py::_upsert_prevention_rules` deletes and rewrites its rules, and `intelligence_hygiene.py::_cleanup_old_data` deletes weak rules after 30 days.
- **Offers are not only patterns.** `dispatch_pattern_offered` holds every offered item, so also suggestions and rules. The 5,628 do not show that patterns are offered each day.

## Decision

**1. One life for every proposal.** A kind is `suggestion`, `antipattern`, `rule` or `pattern`. Every generator hands its finding to the one store of ADR-065, `prevention_rule_store.py`, and writes no row that a prompt can read.

| State | Who moves it there | Proof |
|---|---|---|
| `proposed` | a generator, through the store | a row in `learning_proposal` |
| `adopted` | the operator, `vnx learning decide-rule` | the record `approved` and its active activation, both |
| `rejected` | the operator, same command | the record, with the code `wrong`, `duplicate` or `little_value` |
| `deactivated` | the operator, `deactivate_pattern_activation.py`, or the reconciliation of decision 8 | the record and `active = 0` |
| `expired` | the nightly run, by the rule of decision 3 | the record, with the day it was presented |

   - **The record** stays `prevention_rule_decisions.ndjson`, append-only, with a minted id. A line gets a `kind`; a line without one is a rule. New lines are `presented`, `expired`, `reopened`, `generator_stopped` and `generator_started`. The record is the truth and the tables follow it.
   - **Identity of a rule or pattern:** a hash over project, kind, generator, scope and normalised text. Never the row number, because a generator rewrites its rows. A rule from the learning loop keeps the `rule_id` of ADR-065.
   - **Identity of a suggestion:** its text comes from a model and differs each night. So a finding is compared with the first text of each proposal that has the same project, category and component. Normalise (lower case, no digits, no punctuation) and compare words plus word pairs. From an overlap of 0.5 (the rule of ADR-072) it joins the best match, the oldest on a tie. Otherwise it opens a proposal, with an id over project, category, component and that first text. Comparing with the first text only keeps a group from drifting.
   - **Evidence** is the number of different sessions or dispatches behind a proposal, never `occurrence_count`. A dispatch that was only offered the text is no evidence.
   - **It comes back after a rejection or a deactivation:** it stays there, and the return is counted and visible. Only a person opens it again, with a new record.
   - **It comes back after an expiry:** nobody judged it, so the first new finding opens it again (`reopened`). It then waits behind everything that was never presented.
   - **Tables** in `quality_intelligence.db`, all with the project in the key (ADR-007): new `learning_proposal`, key `(project_id, proposal_id)`; new `learning_proposal_member`, key `(project_id, source_table, source_ref)`, which ties a captured row to one proposal, so that a second run counts nothing twice. `pattern_activation` keeps its key `(project_id, activation_id)` and gets `source_table`, because a row number alone could point into three tables.
   - The project comes from the store that is open, never from the column: `_store_suggestions` writes none, so the column holds its default.

**2. Nothing undecided reaches a prompt.** The one condition is a function in `pattern_activation.py`, used for all three tables: the row has an active activation in its own project and table, and `valid_until` has not passed. For a rule from the learning loop the ledger verdict of ADR-065 still counts too. A missing table, column, project or state directory gives no row. No setting turns this off.

| Reader | Where the text goes | Condition today |
|---|---|---|
| `failure_prevention.py::_query_antipatterns`, `_query_central` | every dispatch prompt | no decision asked |
| `failure_prevention.py::_query_prevention_rules` | every dispatch prompt | old rules pass |
| `proven_pattern.py::_query_per_project`, `_query_central`, and `_fetch_canonical_row`, which can swap the row | every dispatch prompt | no decision asked |
| `gather_intelligence.py::query_antipatterns`, also through `get_mined_quality_context` and `intelligence_queries.py` | the answer to a T0 or a worker that asks | none, not even project or `valid_until` |
| `gather_intelligence.py::get_mined_quality_context`, `tag_intelligence.py::query_prevention_rules`, `cached_intelligence.py::query_prevention_rules` | the same | old rules pass |
| `build_t0_quality_digest.py::_fetch_injectable_prevention_rules`; `build_prompt_config_tuning`, which shows titles of `pattern_usage` | the state of the T0 | old rules pass; none |
| `dispatch_enricher.py`, its sections for files, duration and rules | prompts of `headless_dispatch_daemon.py` | no decision asked |

   - Outside the condition, each with its reason in the test: `generate_suggested_edits.py` (a person accepts each edit), `dream/consolidator.py` and `vnx_tagger.py` (a model reads rows and returns a reviewed proposal or a tag), `weekly_digest.py` and the dashboard (a person reads them).
   - **The rows injected today stay where they are.** They have no activation, so they stop being offered. Nothing is deleted, and the two deletes named above go: a generator updates by identity, and a weak rule expires.
   - The price: until the first adoption these sections of a prompt are empty. Whether they help is being measured by the A/B window of ADR-069, open since 30 November 2026, and its verdict is not read yet. On 2 January 2027 it had 561 resolved dispatches in the control arm and 545 in the treatment arm, where 200 per arm are needed. It still refuses a verdict, because 54 dispatches of the cohort have no outcome row; 53 of those are readings of a panel or a tie break and no builds. A separate change amends ADR-069 for that before anybody reads the result.

**3. Expiry.** The clock starts when a proposal is **presented**, not when it is made. After `VNX_LEARNING_EXPIRY_DAYS` without a decision it is `expired`, with a record.
   - Expired is not learning. Every count shows adopted, rejected and expired apart, and expired never counts as decided.
   - It fits the operator decision of 12 December 2026. `duplicate` and `wrong` are possible at once. The store refuses `little_value` until 30 days after the proposal was made. Expiry cannot be set below 30 days from the presentation, so that day never comes after the expiry.
   - The other half of that decision, a minimum of use, can only hold for an adopted row, since only that is used. It may be deactivated as `little_value` after 30 days or `VNX_LEARNING_MIN_USES` uses, whichever comes first.

**4. A cap on what a person gets.** At most `VNX_LEARNING_WEEKLY_CAP` proposals per project per ISO week (UTC), as **one** inbox point with ids and counts. `vnx learning review` shows the text, in the terminal only.
   - The order is fixed: adopted rows without effect (decision 6), then never presented before reopened, then most evidence, then oldest, then id. Evidence comes first because a finding of many sessions is the least likely to be chance. The priority that the model gave does not count: nobody checks it.
   - The last place of each week goes to the proposal that waits longest, so weak evidence alone never keeps one away for good.
   - **A waiting proposal does not expire.** `vnx learning status` and the T0 index show how many wait and since when. When that grows, a person raises the cap, or rejects several ids in one command, with a record for each.
   - The point has a fixed id per project and week. It is written first and the `presented` lines follow, so a crash repeats the same point and no clock starts unseen.

**5. A generator can stop.** It stops proposing when, in the last 30 days, at least `VNX_LEARNING_STOP_MIN_DECIDED` of its proposals were presented and decided and none was adopted. The minimum is filled in here: one rejection proves little.
   - The store writes `generator_stopped` with the counts, refuses its new proposals with that code and counts them. The line stands in `vnx learning status` and in the weekly point. Capture goes on, so nothing is lost.
   - **No decisions, only expired ones, or a count that could not be read is `not_measured`, and the generator goes on inside the cap.** A person who did not look proves nothing about the generator.
   - Only the operator starts it again: `vnx learning generator start <id> --reason <text>`. That writes `generator_started`, and the 30 days begin anew. It never starts by itself.

**6. Use and effect.**

| Question | Existing record | Limit |
|---|---|---|
| Was it offered? | `dispatch_pattern_offered`, per item | none |
| Was it used? | `pattern_injection_outcome` | `used` means that a quarter of its words are in the report. That is a hint, no proof |
| Did it help? | the class of failure named at the adoption, counted in `t0_receipts.ndjson` over equally long windows before and after | a proposal without such a class is `not_measured` |

   - `confidence_events` is no effect. It says that a dispatch ended well, also when the text did nothing.
   - **No effect** is: 30 days and the minimum of uses have passed, both counts could be read, and the failures did not go down. The row then comes first in the next weekly point, with the question to deactivate it. It stays on until a person decides.
   - **Why the record of use stopped.** `receipt_processor.sh::_psr_record_adoption` runs for a report that is booked as `task_complete`, or as `dispatch_finished` with success. Since #2375 (5 November) a report of the new lifecycle is booked as `report_ingested`, and #2399 (6 November) made that lifecycle the default. The end line is written by the door and does not pass this function. The contract check had the same gap and was repaired in #3568; this hook was not. Confidence goes on because it hangs on the end line itself (`payload.py`).
   - Two reservations. The audit counts only `used = 1`, so its date is the last match, not the last record. And `VNX_INJECTION_WHY_ENABLED` is off by default, and without it no row is written at all. The repair has to check both in the store.

**7. The old rows enter once.** `vnx learning import`, per project. Without `--apply` it only counts.
   - The 20 rules enter as `proposed`. Of the three other kinds together at most 20 groups follow, those with the most evidence and at least two sessions or dispatches. At the default cap that is eight weeks for a person.
   - Every other group enters as `expired` with the code `imported_unseen`. This is the only expiry without a presentation. The operator makes it as one decision, with one record: the number of groups and a hash over their sorted ids. A new finding opens such a group again, with its old evidence.
   - A suggestion of a restricted or unknown origin stays captured and never becomes a proposal, as the bridge does now. The same for priority medium and low. Both are counted.
   - **The dry run shows, per kind:** rows read; rows left out, per reason; groups, and the size of the largest; groups with one member; what would be proposed and what would expire; rows that a reader offers today and would no longer offer; rows that could not be read. Rows read must equal rows left out plus rows in groups plus rows that could not be read. If not, or with one unreadable row, `--apply` refuses.
   - `--apply` needs the hash of that dry run and refuses when the rows changed since. The first real run is one project, after the operator saw the numbers. A second run adds nothing.

**8. An interrupted change is never shown as adopted.** The order: check, then append and fsync the record, then one database transaction with the row, its activation and the state.
   - Adopted needs both. A record without an active activation shows as `approved, not active` and is not counted as adopted.
   - The reconciliation runs at the start of every `vnx learning` command and in the nightly run. It repeats the transaction; the activation id is fixed, so this gives no second row. A locked database is tried again. When the activation is refused for good (the text changed, the row is gone), it writes `deactivated` with the code.
   - Switching off has the same order, so after a crash the text can be offered until the next reconciliation, at most a day. An activation without an approval in a readable record is switched off and named.
   - A record that cannot be read changes nothing. Every count is then `not_measured`.
   - `decide-rule` does the whole of this itself. `VNX_LEARNING_LOOP_PERSIST` no longer decides whether an approval works.

**9. The pieces.** A piece that touches `config_registry.py`, `operator_queue.py` or `receipt_processor.sh` is on a security path: at most 300 lines. The others: 800.

| # | Name and main files | What a user sees | Test | Needs |
|---|---|---|---|---|
| 1 | Undecided antipatterns out: `pattern_activation.py`, `failure_prevention.py`, `gather_intelligence.py` | no undecided suggestion in a prompt | an undecided row is absent at each reader, also central; the census covers `antipatterns` | the verdict of ADR-069 |
| 2 | The same for rules and patterns, and the two deletes: the other readers of decision 2, `pattern_extractor.py`, `intelligence_hygiene.py` | prompts hold decided text only | the census covers all three tables; no row disappears in a nightly run | 1, the verdict of ADR-069 |
| 3 | The store and the tables: `prevention_rule_store.py`, `quality_db_init.py`, `intelligence_bridge.py` | `vnx learning status` counts each state | the finding of the next night is the same proposal; two projects stay apart | 1 |
| 4 | Decide and activate: `vnx_cli/commands/learning.py`, `learning_loop.py` | one command adopts, rejects or switches off | a crash after each write; `little_value` refused on day 29 | 3 |
| 5 | The weekly point: `operator_queue.py`, `config_registry.py` | one inbox point per week, and how many wait | the cap, the order, the last place; a crash gives one point | 4 |
| 6 | Expiry: the nightly job, `config_registry.py` | expired, counted apart | nothing unseen expires; an unreadable date expires nothing | 5 |
| 7 | Import: a new command | the numbers, then the old rows in place | the sum holds; a second run adds nothing; no row is deleted | 6 |
| 8 | Stop and start: the store, `config_registry.py` | a stopped generator with its counts | no decisions never stops one | 6 |
| 9 | The record of use: `receipt_end_hooks.py`, `receipt_processor.sh` | use is recorded again | a `report_ingested` with a good end line gives one record | - |
| 10 | Effect: a reader over the records, `config_registry.py` | effect, no effect or not measured | a missing count is `not_measured` | 5, 9 |

   Piece 1 needs no migration: as long as `pattern_activation` has no `source_table`, no antipattern can be decided and the condition gives none.

   **Pieces 1 and 2 wait until the verdict of the window of ADR-069 is booked.** The operator closes the window then. They change what the treatment arm gets, so earlier they would spoil the measurement. A refusal is no verdict, and they keep waiting. What each verdict means here:
   - `treatment_better`: the operator decides first whether the undecided texts go out at once, or only after a first round of adoptions. In the second case pieces 3 and 4 go before piece 1, because without them nothing can be adopted.
   - `control_better`, `equivalent_within_5pp` or `inconclusive`: pieces 1 and 2 go on as written.
   - The life of a proposal (decisions 1 and 3 to 8) does not depend on the verdict.

## Settings

All are integers with scope `project`. None needs an approval: none of them can bring a text into a prompt. The registry knows a minimum and no maximum, so the reader checks the upper bound. A value outside the range or that cannot be read stops that step with a code; it never falls back in silence.

| Name | Default | Range | For |
|---|---|---|---|
| `VNX_LEARNING_EXPIRY_DAYS` | 30 | 30 to 365 | days from presentation to expiry |
| `VNX_LEARNING_WEEKLY_CAP` | 5 | 1 to 20 | proposals presented per week |
| `VNX_LEARNING_MIN_USES` | 10 | 1 to 1000 | uses before a judgment on value or effect |
| `VNX_LEARNING_STOP_MIN_DECIDED` | 5 | 1 to 100 | decisions before a generator can stop |

The 30 days of `little_value` and of the stop are fixed: the first is an operator decision, the second follows it.

## Risks, and the test that holds each

| Risk | Test |
|---|---|
| A new reader forgets the condition | the census of `test_prevention_rules_reader_census.py`, for three tables |
| An activation of a rule opens an antipattern with the same number | same number in two tables, one activated |
| Different findings fall into one group | a fixture with near texts; the dry run shows the largest group; the review shows every text of a group |
| A cap hides a proposal | the longest waiting one is in each week; the sum of all states equals all proposals |
| A lost record reads as zero | a missing, empty and broken record give `not_measured` |
| Text of a private session leaves the machine | the inbox point holds ids and counts only; restricted origins give no proposal |
| The treatment changes inside an open A/B window | none: pieces 1 and 2 wait until the verdict of ADR-069 is booked, and the operator closes the window of `VNX_INTEL_AB_WINDOW` then, before they go live (decision 9) |

## Consequences

- A person gets one point per project per week. Thousands of rows stay readable and ask nothing.
- The intelligence part of a prompt gets shorter at once and grows only with decisions.
- The columns `status` and `acted_on_at` of `improvement_suggestions` stay unused. The learning route of the audit reads the decision record instead, from piece 4 on.
- **The way back:** revert the piece. Tables and columns are only added and old rows are untouched. After a revert of piece 1 or 2 undecided text is offered again, so that is an operator decision.

## Alternatives, rejected

- **Adopt automatically above a confidence.** The number comes from the generator or from dispatches that ended well, and neither says that the text is right. It would also break the rule of ADR-065.
- **Delete the suggestions.** It loses the evidence for a finding that returns, and it cannot be undone. Out of every prompt and expired costs the same attention: none.
- **One inbox point per proposal.** Thousands of points would bury the ones that matter.
- **Switch the generators off.** This is the strongest alternative: nothing was ever adopted, and the nightly analysis costs model calls. But nobody was asked either, so the zero says nothing about the generator. Pieces 1 and 2 remove the harm; decision 5 then gives this answer with evidence. If nobody decides on the weekly points for two months, switching off is the better choice, and that is a question for the operator, not a rule.

## What this does not do

It builds nothing and repairs no record of use. It does not touch the proposals of ADR-072, the edits of `vnx suggest` or the dream reviews, which have their own decision. It does not judge whether a suggestion is good.
