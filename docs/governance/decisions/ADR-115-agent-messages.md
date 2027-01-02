# ADR-115 - Agents send each other messages through one ledger

**Status:** Proposed 2026-12-22 (track `agent-messages`, MSG-0, dispatch `dlv-da8949f21191`). Accepted when it merges.
**Date:** 2026-12-22
**Decided by:** the design of track `agent-messages`; the operator put the track first on 2026-12-22 and decided the two open points and one exception the same day: see `Operator decisions of 22 December 2026`.
**Cross-refs:** ADR-005 (append-only ledger), ADR-007 (`project_id`), ADR-063 (unknown is never zero), ADR-075 and ADR-090 (account slots), ADR-076 (operator queue), ADR-077 (decision ids), ADR-087 (configuration), ADR-100 (builder sandbox), ADR-104 (codex review seat). ADR-111 to ADR-114 are reserved by other work.

**Deterministic or model.** Everything here is deterministic: a schema, a transition table, a fold, fixed reason codes, a pattern list for secrets. No model decides anything. The one model is the agent that reads a message, and only its `ack` counts as evidence that it did.

## Context

Agents reach each other through session names. A name dies with a rotation, a session on the other account is invisible, and nobody sees a request that was left lying.

Measured on 2026-12-22 between 14:31 and 14:37 with two small test sessions: Claude Code 2.1.355 with Haiku 5.5, and Codex 0.177.0. **Each case was measured once.**

| Harness | Case | Result |
|---|---|---|
| Claude Code (`FileChanged` hook, `asyncRewake`, exit 2) | just started, no turn yet | awake, answer after 4 s |
| | idle, bell file replaced with `mv` | awake after 2 s |
| | idle, half-typed text in the input | awake after 4 s, the text stayed |
| | three rings in a row | one hook, one answer |
| | busy with a 14 s task | arrived after the task |
| | a question open on the screen | not awake in 12 s; arrived right after the question was answered |
| Codex (`codex queue --thread <id> --message`) | idle, session open | answer after 3 s, no `--resume` |
| | busy with a 12 s task | answer after the task (14 s) |
| | unknown thread id | exit 1 with an error |
| | window closed, without `--resume` | still an answer within 10 s; probably the codex daemon, not checked |
| | window closed, with `--resume` | answer within 14 s |
| **Not measured** | Claude Code on Opus; a session idle for hours or after compaction | unknown |
| | a real permission prompt (the open question only approximates it) | unknown |
| | a session on the other account; a full 5-hour window | unknown |
| | Linux and WSL2; any other harness | unknown |

What follows from it: a bell is not an instruction from the operator (Haiku said twice that the text did not come from the user, and once did not act on it); one ring is not one message; a session that waits for an answer hears the bell only afterwards; a closed Codex window is not off; a ring command that succeeds says nothing about reading.

## Decision

**1. Write first, ring after.** A message exists when its line is in the ledger and fsynced. If the ledger cannot be written, `send` fails with exit 4 and nothing rings. The bell carries no content, and a lost bell loses no message.

**2. One append-only ledger per machine, outside the project stores:** `~/.vnx-data/_messages/messages.ndjson`, with the lock file `messages.ndjson.lock` and the directory `bells/` beside it, and nothing else. State always follows from the lines; there is no second truth, no rotation and no compaction (about 190 messages a day is a few MB a month).

- This is a canonical ledger in the sense of ADR-005: a decision is a line first, and a correction is a new line. It is no database table, so ADR-007 does not bind it, but every line carries `project_id` all the same, stamped from the acting role and never guessed.
- Why here: `.vnx-data` is in `HOME_DENY_RELS` (`scripts/lib/claude_sandbox.py`), so a sandboxed Claude builder or reviewer cannot read it (ADR-100). The codex review seat denies that list only when the content boundary file denies something; without that, assume it can read the file (ADR-104, threat model). The underscore keeps the name outside the project-id grammar `^[a-z][a-z0-9-]{1,31}$`.
- Some readers scan `~/.vnx-data/*/state` or `*/health`. The directory therefore never holds a `state` or `health` entry.
- `VNX_MSG_DIR` moves it: a registry key with scope `global`, because two values on one machine would be two ledgers. The resolved path must lie below `~/.vnx-data/` with a first component that starts with `_`; anything else is refused with `msg_dir_refused`, because it would leave the sandbox deny.
- Directory mode 0700, files 0600. A symlinked, foreign-owned or non-regular ledger is refused as unreadable.

**3. A message.** `send` checks every field before anything is written.

| Field of `sent` | Rule |
|---|---|
| `message_id` | `M-` plus the first 16 hex of sha256 over the JSON list `[from_role, idempotency_key]` |
| `idempotency_key` | required, `^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$`. The same key with the same content returns the existing message and writes nothing; with other content it is `idempotency_conflict` |
| `project_id` | of the sender |
| `from_role`, `to_role` | `<project_id>/<role>`, role name `^[a-z][a-z0-9-]{0,31}$` |
| `from_session`, `from_account`, `from_harness` | from the sender's listener line. Account is `vnx`, `sm` or `unknown` (ADR-075, ADR-090), never a mail address, uuid or folder. Harness is `claude_code`, `codex`, `deepseek_harness` or `unknown` |
| `kind` | `request`, `blocker` or `info` |
| `data_class` | `public`, `own`, `client` or `private`; required, no default |
| `body` | at most 4096 bytes of UTF-8. Empty for `client` |
| `ref` | path, PR or decision id, at most 512 bytes, else `null`. Required for `client` |
| `reply_to` | an existing `message_id` between the same two roles, else `null` |

The optional `note` of an `update` is at most 1024 bytes. One line is at most 32768 bytes. A text that is too long is `field_invalid` with the field, its size and the limit in bytes, never the text.

**4. States and transitions.** The states are `new`, `taken`, `waiting`, `done`, `declined` and `unknown`. An `info` ends at `taken`. Ring attempts, reports and confirmations are lines of their own and never change the state. The table is complete: any other transition is `transition_refused`.

| From | To | Who may do it | What it needs |
|---|---|---|---|
| (none) | `new` | holder of `from_role`, with `send` | every send check passes |
| `new` | `taken` | holder of `to_role`, with `ack` | the read check passes for this session now |
| `taken` | `waiting` | holder of `to_role`, with `update` | kind is not `info` |
| `taken`, `waiting` | `done` | holder of `to_role`, with `update` | kind is not `info` |
| `taken`, `waiting` | `declined` | holder of `to_role`, with `update` | kind is not `info` |
| `taken`, `waiting` | `unknown` | `listen`, `release --role` or `sweep` | the holder is gone without a planned rotation and its conversation did not come back (amendment of 2 January 2027); kind is not `info` |
| any | `unknown` | the fold, no line | a damaged line, as decision 5 says |
| `unknown` | `new`, `done`, `declined` | holder of `from_role`, with `update --state <state> --decision <id>` | a decision id `^B-[0-9]{8}-[0-9a-f]{8}$` (ADR-077), after the operator answered |

The last row is the only way out of `unknown`. An `unknown` message is never executed again by itself, because doing work twice can do harm. The ledger checks the form of the decision id and records it; it does not prove the decision. `ack` reads and writes under one lock, so a second `ack` gets `already_taken` with the holder.

**5. A damaged line never makes a message executable again.** Damaged is: no complete JSON object, an unknown `schema` or `event`, a missing or invalid field, a transition outside the table, or a listener line whose `generation` is not its line number. A torn last line is closed with a newline by the next writer. Nothing is repaired or removed. `message_id` is always the first key and `event` the second, so a torn line usually still names both.

- **`message_id` readable:** that message becomes `unknown`, whatever its state was. If its `sent` line is the lost one, there is no sender or content left: it stays `unknown`, `status` lists it, and the sender sends again under a new key.
- **`message_id` not readable:** the lost line may have been a `taken`. Every message that is `new` at that line becomes `unknown`, and `taken` and `waiting` stay as they are.
- **`message_id` reads `null`:** no message changes.
- **`event` is `listener` or not readable:** every role loses its holder until a session runs `listen` again.
- In all cases `status` prints the line number and exits 5.

**6. Roles come from a file.** `VNX_MSG_ROLES_FILE` (scope `global`) names it: `{"version": 1, "roles": [{"role", "dir", "accounts", "max_class"}], "routes": [{"from", "to"}]}`. All four role fields are required. Without the key, every project in `~/.vnx/projects.json` has the role `<project_id>/t0` with its registered path, accounts `["vnx"]` and highest class `own`. A named file that is missing, unreadable or invalid, or two roles with the same resolved `dir`, is `roles_invalid`; there is no silent fallback to the default.

The sender follows from the working directory: the longest registered `dir` that contains it, compared by path components after resolving. No match is `role_unknown`.

**7. One listener per role.** A listener is the session that holds the role: session id, harness, account, process with start time, and a **generation number**, which is the line number of its own `listener` line. It only rises and is never used twice. `send`, `ack` and `update` need the caller to be the current holder: another session is `not_listener`, a session that held the role before is `generation_stale`.

There is no heartbeat: a silent session is not dead. For Claude Code the process counts, with its start time because numbers are reused; only a positive "dead" is dead, and an unreadable process counts as alive. A Codex listener lives until it releases or is released, because a closed window keeps running.

| Situation at `listen` or `release` | Outcome |
|---|---|
| the session's account is not in the role's `accounts`, or is `unknown` | `account_not_allowed` |
| nobody holds the role | registered; after a release the same conversation keeps its messages, for another one `taken` and `waiting` become `unknown` (amendment of 2 January 2027) |
| same session, same process | the current holder is returned, no line |
| same process, new session id (`/clear`) | same listener, new generation, messages stay `taken` |
| planned rotation with a valid run id | taken over, messages stay `taken` |
| old process is dead | taken over; the same conversation keeps its messages, for another one `taken` and `waiting` become `unknown` (amendment of 2 January 2027) |
| old listener alive or not provably dead, no run id | `role_held`, with the holder in the message |
| run id used before, of another role, holder or successor, or without a valid `takeover.json` | `run_id_refused`. A run id proves one takeover |
| run id this session used itself, its listener line is still the last one of the role with no damaged line after it, and the proof is readable, of this role and names it | as without a run id; the line holds none |
| `release` by the holder | released; `taken` and `waiting` stay, until another conversation takes the role or the sweep finds the release too old (amendment of 2 January 2027) |
| `release --role <role> --decision <id>` (a Codex thread that no longer answers) | released; `taken` and `waiting` become `unknown`, with the decision id on the line |
| old session writes after the takeover | `generation_stale` |

`listen` runs in the SessionStart hook; for Codex the start package or the user runs it. `release` runs in SessionEnd, but not when the process lives on (`/clear`). In a planned rotation the new session takes over before the old one ends, so the old `release` is `generation_stale` and frees nothing. The hook does nothing in a session that a dispatch lane started, so a builder never takes a role.

**The proof of a planned rotation is a file.** Before it opens the new window, the spawner writes `takeover.json` in the run directory of that rotation, atomically:

```json
{"run_id": "rotation-20261222-150000-4242", "role_dir": "/path/to/project", "from_session": "5b0e6c1a", "to_session": "c41d90aa"}
```

A run id is valid only when that file exists, `run_id` is the run asked for, `role_dir` resolves to this role by the rule of decision 6, `from_session` is the current holder and `to_session` is the session that listens. One exception: a role that never had a listener line, in a ledger without a damaged line, is registered with such a run id without a check of `from_session`, because the old session of the first rotation started before the mailbox did and there is nothing to compare it with (with a damaged line "never" is not certain). A missing or unreadable file, or a missing or empty field, is `run_id_refused`. The message then says to repair the rotation, not to release: without this holder the taken messages become `unknown` (amendment of 2 January 2027). Today the run directory holds no session id of the predecessor. MSG-2e builds the writer in `scripts/t0_rotate_spawn.sh`; MSG-2a only reads the file.

**8. Two checks.** The check on send and the check on every read are separate, and the second one does not trust the first.

*On send* the class is settled first. The sender declares it; `content_class.py` classifies the sender's directory and any path in `body`, `ref` and `note`. A client folder gives `client` and a personal folder `private`, and the sender cannot lower that. `own` and `fabric` folders give the declared class. An origin that classifies as `unknown` is `class_unknown`. There is no second list of client folders. **The first version accepts only `public` and `own`**; `client` is refused with `class_not_enabled` and `private` with `private_refused`. The secret scan runs before the write, so a secret reaches neither the ledger nor an error message.

*A sender in a client folder.* The folder of `operating` lies under a client root, so without an exception that role can receive and never send. The operator decided that it may send `own` messages without client data (B-20261222-0b0cc0eb). When `content_class.sender_may_declare_own(directory)` returns exactly `True`, the directory of the sender counts as `own`. The rows stand in the boundary file of decision 9:

```json
{"own_message_senders": [{"dir": "/path/to/the/role", "decision": "B-20261222-0b0cc0eb"}]}
```

The match is exact on the resolved directory; a subfolder does not match. The exception covers only the directory of the sender: a client or personal path in `body`, `ref` or `note` still gives that class. A relative word that holds a slash, or a dot after its first character, counts as a path, whether or not the file exists, when its first component exists below that directory or when it ends in a file suffix such as `.md`; any other relative word (`origin/main`, `1.13.0`) is prose, and a file elsewhere is named by its absolute path. A relative or absolute path is also followed on disk from its first component, so a name in it may hold spaces and other delimiters, also when it is quoted, escaped with a backslash or percent-encoded. The check does not see a name that is written differently from the one on disk (other capitals, a glob), or one that is broken over two lines. A text that is as a whole the name of an existing entry of that directory counts too; a bare word inside a sentence is prose, also when a folder of that name exists. An absent function, an exception or any other value means no exception, so the class of the folder stands.

*On every read* (`inbox`, `show`, `ack`, `update`) the session that reads now is judged, with the account and harness of its listener line. When the check refuses, only the id, the sender and the reason code appear. The highest class per reader is the lowest of three: the `max_class` of the role, this ceiling, and the operator's rule of decision 9.

| Reader | Ceiling |
|---|---|
| Claude Code | the class of the role |
| Codex | `own` |
| DeepSeek harness | `public` |
| unknown account or unknown harness | nothing, `reader_unknown` |

`status` and everything sent to the operator hold no message text: only id, roles, kind, state and age. `inbox` shows the sender and class and marks the text as data from another agent. Routes: every `t0` role to `operating/t0` and back; any other route stands in the roles file.

**9. Which provider may read which class is configuration.** It lives in `~/.vnx/content_boundary.json`, per provider, per class and per project. `content_class.py` is its only reader, and `vnx msg` asks that module:

```json
{"provider_class_rules": [{"provider": "claude", "classes": ["public", "own"], "projects": ["vnx-dev"], "decision": "B-20261222-0a1b2c3d"}]}
```

- `provider` is `claude`, `codex` or `deepseek`; `projects` names the `project_id` of the message. There is no wildcard. These rows cover messages only and permit no other use of a provider.
- **A missing rule means closed**, for every provider, Claude included. A missing or unreadable file, an unknown provider or class, or a malformed row of this key closes everything (`boundary_unreadable`).
- Only the operator widens it. Each change first gets a line in `~/.vnx/content_boundary_audit.ndjson` (`ts`, `actor`, `old`, `new`, `decision`) and then replaces the file atomically. The same holds for `own_message_senders`. MSG-2d builds the reader; the writer is a separate build outside this contract. Until the reader is merged and the rows are in the file, no message text is shown to anyone and no message can be taken.

**10. The doorbell.** Only `request` and `blocker` ring. The text is fixed: `Post for <role>: run "vnx msg inbox"`.

| Harness | Bell |
|---|---|
| Claude Code | `bells/<project_id>__<role>.bell`, replaced with a rename. SessionStart gives the path through `watchPaths`; a `FileChanged` hook with `asyncRewake` prints the text and exits 2 |
| Codex | `codex queue --thread <session> --message <text>` |
| any other | none; the message waits for the next `inbox` |

- An attempt is `failed` (the command gave an error), `unverified` (no error, no confirmation yet) or `rung` (confirmed). Only an `ack` or a confirmation turns `unverified` into `rung`.
- A role without a listener is not rung and no attempt is used.
- An agent never changes its own bell file. The bell is not an instruction from the operator: the T0 role gets one line that says to read `vnx msg inbox` on a bell; other roles get it in their own `CLAUDE.md`, from their owner.
- `vnx guard install --bell on` registers the same hooks at user level, for every account; such a hook acts only in the folders of the roles file and never uses the default roles.

**11. The ring back.** The sender of a `request` or `blocker` gets one ring for each arrival in `waiting`, `done`, `declined` or `unknown`. `inbox` shows that outcome until the sender confirms it with `vnx msg ack <message_id>`, which writes `outcome_seen`. An outcome that nobody claimed a ring for, after a crash or a damaged line, is rung by the next sweep. A receiver's `ack` and a confirmation never ring, so there is no loop. A sender that settles its own `unknown` request is not rung for that, and `inbox` shows it no outcome of that message.

**12. The sweep.** `vnx msg sweep` is a command without a model. A `request` or `blocker` without `ack` rings again after 2 minutes, at most twice. After the last wait it becomes one point in `vnx inbox` of the sender's project, also when no bell was possible. The same happens for `unknown` and for 24 hours in `taken` or `waiting`. A sweep gives one ring per role per round, however much is due; each message gets its own claim and result.

- **One attempt, one ringer.** Every ringer, `send` included, first writes `ring_claimed` with message, cause and attempt number under the lock and rings afterwards. A second ringer sees the claim and skips. A crash after the claim uses that attempt up.
- **One report per message and reason.** The point has ref `msg:<message_id>:<reason>` with reason `no_ack`, `unknown` or `stale`, and `revisie` counts how often the message got there. The point id follows from those, so the sweep opens the point first and writes `report` after it: a repeat after a crash gives the same point.
- `vnx inbox` refuses a `msg:` ref today (`_REF` in `scripts/lib/operator_queue_ask.py`). MSG-3b adds the form and its reader there. The point closes only when the ledger shows that the message left that state; an unreadable ledger is `unknown`.
- The limits are settings. A timestamp that cannot be read or lies in the future counts as overdue.

**13. Two switches.** `VNX_MSG_ENABLED` (default off) and `VNX_MSG_DOORBELL` (default on; off stops only the bell). Turning on needs a fixed runner: the first write command that sees the switch on writes a `switch` line, and only when a `sweep` line with a named runner is at most 15 minutes old; else `sweep_stale`. When that stamp grows old later, writing and reading go on and `status` and the session start show an error. While the switch is off, `inbox`, `show`, `status`, `release` and `sweep` still run, and `sweep` then only writes its stamp and, when needed, the `switch` line for off. Way back: both off, and agents work through session names as today.

The runner is the porter of the session manager, every 5 minutes. A temporary timer instead is a hard stop that the operator decides.

## Operator decisions of 22 December 2026

**(a) One box for both accounts** (B-20261222-116c05ce). Client content goes into it only as a reference, never as text.

- `VNX_MSG_CROSS_ACCOUNT` (scope `global`, needs approval) keeps its default 0 in the code, because another installation has not decided this. On the operator's machine it goes to 1 when messages are turned on.
- While it is 0, a send to a role that may run on another account than the sender's, and a read by another account than the sender's, is `account_crosses`. `client_crosses_account` applies whatever the key says.
- Two files would add no protection, because both accounts are the same macOS user.

**(b) Messages: Claude and Codex may read `public` and `own`; DeepSeek reads nothing** (B-20261222-9b71eea2). This becomes rows of `provider_class_rules` for `claude` and `codex`, and no row for `deepseek`. The ceiling table of decision 8 stays a ceiling and permits nothing by itself: a DeepSeek session sees only id, sender and reason code.

**(c) All other use of a provider** (B-20261222-116c05ce, B-20261222-73d93b13):

| Content | Codex | DeepSeek |
|---|---|---|
| personal | never | never |
| client projects | closed, except one project that the operator named in his own file | closed, with the same exception |
| his own products, content and strategy | allowed | closed |
| his own code, and public text | allowed | allowed |

The rules stand in one file, the boundary file of decision 9. A missing rule is closed, and only the operator widens.

**(c) is decided and not enforced at the dispatch door.** The door does not read `content_class.py` today, and that module still names codex as allowed for client and personal content. The enforcement is a separate build, not part of this contract. It needs rules of its own beside `provider_class_rules`, because (b) and (c) differ: DeepSeek may work on his own code and may read no message.

## What this does not do

- **It stops mistakes, not a hostile process.** Both accounts run as the same macOS user. Any process of that user outside a sandbox can read the file or append a line to it. Two separate ledgers would not change that.
- **A message is never an approval.** The ledger has no field for one. `ref` may name a decision, and the receiver looks that up at its source.
- It does not prove that an agent read or did anything beyond its own `ack` and `update`.
- Not in this track: the porter, the Mission Control page, OpenCode and DeepSeek Harness support, standing approval, and starting a role that is off.

## Build contract

Nine builds work from this section. Each owns its own files; no two edit the same file.

| Build | Module | Also owns |
|---|---|---|
| MSG-1 | `scripts/lib/agent_messages.py` | `bin/vnx`, `scripts/lib/vnx_mode.py`, `scripts/msg_cli.py` with every subcommand, `docs/EXIT_CODES.md` |
| MSG-2a | `scripts/lib/agent_message_roles.py` | - |
| MSG-2b | `scripts/lib/agent_message_policy.py` | - |
| MSG-2c | `scripts/lib/agent_message_read_policy.py` | - |
| MSG-2d | `scripts/lib/content_class.py`: `provider_may_read` and `sender_may_declare_own` | no other module of this track |
| MSG-2e | `scripts/t0_rotate_spawn.sh`: the writer of `takeover.json` | - |
| MSG-3 | `scripts/lib/agent_message_bell.py` | the three hooks and their settings, the line in the T0 role. Session start may cost at most 200 ms more, measured before and after |
| MSG-3b | `scripts/lib/agent_message_sweep.py` | the `msg:` ref in `scripts/lib/operator_queue_ask.py` |
| MSG-K | `scripts/lib/config_registry.py`: all `VNX_MSG_*` rows | - |

### Ledger lines

UTF-8, one object per line, no spaces, `message_id` first, `event` second. `ts` is UTC. Every field shown is required; `null` only where the example or the text says so. `project_id` is `null` only on a `refused` line of an unregistered sender and on `sweep` and `switch`.

```json
{"message_id":"M-1f0c9a7b2d3e4f56","event":"sent","schema":"agent_message/1","event_id":"E-0000000000000001","ts":"2026-12-22T15:00:00Z","project_id":"vnx-dev","from_role":"vnx-dev/t0","to_role":"operating/t0","from_session":"5b0e6c1a","from_account":"vnx","from_harness":"claude_code","generation":12,"idempotency_key":"timer-1","kind":"request","data_class":"own","body":"Please check the timer.","ref":"PR 3499","reply_to":null}
{"message_id":"M-1f0c9a7b2d3e4f56","event":"transition","schema":"agent_message/1","event_id":"E-0000000000000002","ts":"2026-12-22T15:01:00Z","project_id":"operating","from":"new","to":"taken","by_role":"operating/t0","session":"77aa01fe","generation":9,"cause":"ack","note":null,"decision":null}
{"message_id":"M-1f0c9a7b2d3e4f56","event":"outcome_seen","schema":"agent_message/1","event_id":"E-0000000000000003","ts":"2026-12-22T15:20:00Z","project_id":"vnx-dev","about":"E-0000000000000009","by_role":"vnx-dev/t0","session":"5b0e6c1a","generation":12}
{"message_id":null,"event":"listener","schema":"agent_message/1","event_id":"E-0000000000000004","ts":"2026-12-22T14:59:00Z","project_id":"vnx-dev","role":"vnx-dev/t0","action":"registered","session":"5b0e6c1a","harness":"claude_code","account":"vnx","pid":4242,"pid_started":"Tue Dec 22 14:58:51 2026","generation":12,"run_id":null,"decision":null}
{"message_id":"M-1f0c9a7b2d3e4f56","event":"ring_claimed","schema":"agent_message/1","event_id":"E-0000000000000005","ts":"2026-12-22T15:00:00Z","project_id":"vnx-dev","about":"E-0000000000000001","target_role":"operating/t0","attempt":1}
{"message_id":"M-1f0c9a7b2d3e4f56","event":"ring","schema":"agent_message/1","event_id":"E-0000000000000006","ts":"2026-12-22T15:00:01Z","project_id":"vnx-dev","claim":"E-0000000000000005","outcome":"unverified","detail":"none"}
{"message_id":"M-1f0c9a7b2d3e4f56","event":"report","schema":"agent_message/1","event_id":"E-0000000000000007","ts":"2026-12-22T15:07:00Z","project_id":"vnx-dev","reason":"no_ack","occurrence":1,"point_ref":"msg:M-1f0c9a7b2d3e4f56:no_ack"}
{"message_id":null,"event":"refused","schema":"agent_message/1","event_id":"E-0000000000000008","ts":"2026-12-22T15:08:00Z","project_id":"vnx-dev","command":"send","reason":"route_denied","from_role":"vnx-dev/t0","to_role":"mc/t0"}
{"message_id":null,"event":"sweep","schema":"agent_message/1","event_id":"E-000000000000000a","ts":"2026-12-22T15:10:00Z","project_id":null,"runner":"porter","rung":0,"reported":0}
{"message_id":null,"event":"switch","schema":"agent_message/1","event_id":"E-000000000000000b","ts":"2026-12-22T15:11:00Z","project_id":null,"state":"on"}
```

- `event_id` is `E-` plus 16 random hex. `cause` is `ack`, `update`, `takeover`, `release` or `decision`. `action` is `registered`, `renewed`, `taken_over` or `released`; `pid` and `pid_started` are `null` for Codex. `command` is `send`, `ack`, `update`, `listen` or `release`.
- `about` is the `event_id` of the `sent` or `transition` line that caused the ring. An `unknown` made by the fold has no line; its `about` is `line:<number>` of the damaged line. Attempts count per `about`: at most 3 for `new` (1 by `send`, 2 by `sweep`), exactly 1 for an outcome.
- `detail` is `none`, `command_failed`, `command_missing`, `timeout`, `bell_unwritable` or `listener_gone`; never output of the command. `runner` is `null` for an ordinary call, which never counts as a fixed runner.
- A `refused` line never holds a body, `ref`, key, note or pattern name, and `message_id` is the target of `ack` or `update` only when that message exists. A role that is not registered is written as `null`: its text may be the secret. A read refusal, `disabled` and a ledger error write no line.

### Reason codes

| Raised by | Codes, in the order they are tested |
|---|---|
| core | `disabled`, `sweep_stale`, `msg_dir_refused`, `config_invalid`, `field_invalid`, `secret_detected`, `idempotency_conflict`, `message_unknown`, `already_taken`, `transition_refused`, `decision_missing`; for a failing lookup `roles_unavailable`, `listener_unavailable`, `policy_unavailable` |
| roles | `roles_invalid`, `role_unknown`, `session_unknown`, `not_listener`, `generation_stale`, `account_not_allowed`, `role_held`, `run_id_refused`, `decision_missing` |
| send policy | `role_unknown`, `sender_unknown`, `route_denied`, `boundary_unreadable`, `class_unknown`, `private_refused`, `class_not_enabled`, `client_body`, `client_ref_missing`, `client_crosses_account`, `account_crosses`, `class_exceeds_role`, `rate_limited` |
| read policy | `reader_unknown`, `not_party`, `private_refused`, `class_not_enabled`, `client_crosses_account`, `account_crosses`, `class_exceeds_role`, `boundary_unreadable`, `provider_closed` |

The three `client_*` codes are reserved until the policy modules cover `client`. When they do, `client_crosses_account` applies whatever `VNX_MSG_CROSS_ACCOUNT` says.

### Exit codes of `vnx msg`

| Code | Meaning |
|---|---|
| 0 | done; also an `inbox` that withheld text, and a repeated key with the same content |
| 1 | unexpected error; nothing may be assumed |
| 2 | wrong arguments |
| 3 | refused; the reason code is the first word on stderr |
| 4 | the ledger could not be written or locked: no success, no ring |
| 5 | the ledger is unreadable, or `status` found an error (damaged line, old sweep stamp) |
| 6 | `disabled` or `sweep_stale` |
| 69 | the module of this subcommand is absent |

### Settings

All in `config_registry.py`, scope `global`, added by MSG-K and only read by the other builds: `VNX_MSG_DIR`, `VNX_MSG_ROLES_FILE`, `VNX_MSG_ENABLED` 0, `VNX_MSG_DOORBELL` 1, `VNX_MSG_CROSS_ACCOUNT` 0, `VNX_MSG_RATE_PER_HOUR` 20 (`sent` lines per route), `VNX_MSG_RING_AFTER_S` 120, `VNX_MSG_RING_RETRIES` 2, `VNX_MSG_STALE_H` 24, `VNX_MSG_RETURN_S` 7200, `VNX_MSG_SWEEP_FRESH_S` 900. `VNX_MSG_DIR`, `VNX_MSG_ROLES_FILE`, `VNX_MSG_ENABLED` and `VNX_MSG_CROSS_ACCOUNT` need approval. The registry leaves paths out as a rule; the two paths here are a named exception, so that one machine has one value. A value that does not parse is `config_invalid`.

### Functions

`now` is an aware UTC `datetime`. Records are frozen dataclasses of `agent_messages.py` with the field names of the ledger lines: `Message` (the `sent` fields plus `state`, `state_about`, `occurrences`, `outcomes_unseen`) and `Listener` (the `listener` fields).

```python
# agent_messages.py (MSG-1)
class MessageError(Exception): ...                       # base; .code is a reason code or ""
class Refused(MessageError): ...                         # exit 3 (6 for disabled, sweep_stale)
class LedgerUnwritable(MessageError): ...                # exit 4
class LedgerUnreadable(MessageError): ...                # exit 5
class Fold: messages: Mapping[str, Message]; listeners: Mapping[str, Listener]; last_line: Mapping[str, Listener]; run_ids: frozenset[str]; claims: Mapping[tuple[str, str, int], str]; rings: Mapping[str, str]; reports: frozenset[tuple[str, str, int]]; last_runner_sweep: Optional[datetime]; switched_on: bool; damaged: tuple[tuple[int, Optional[str]], ...]; line_count: int
def msg_dir() -> Path                                    # Refused(msg_dir_refused, config_invalid)
def read_fold(directory: Path) -> Fold                   # shared lock. LedgerUnreadable. No directory: an empty Fold
def transact(directory: Path, build: Callable[[Fold], Sequence[Mapping]], *, now: datetime) -> tuple[Fold, tuple[dict, ...]]
def claim_ring(directory: Path, message_id: str, about: str, attempt: int, target_role: str, *, now: datetime) -> Optional[str]  # event_id, None when claimed before
def record_ring(directory: Path, message_id: str, claim: str, outcome: str, detail: str, *, now: datetime) -> None
def send(directory: Path, *, cwd: Path, to_role: str, kind: str, data_class: str, body: str, ref: Optional[str], reply_to: Optional[str], idempotency_key: str, now: datetime) -> Message
def ack(directory: Path, message_id: str, *, cwd: Path, now: datetime) -> Message
def update(directory: Path, message_id: str, *, cwd: Path, state: str, note: Optional[str], decision: Optional[str], now: datetime) -> Message
def inbox(directory: Path, *, cwd: Path) -> tuple[dict, ...]   # the whole box of the role; a refused message is {message_id, from_role, reason}
def show(directory: Path, message_id: str, *, cwd: Path) -> dict
def status(directory: Path, *, now: datetime) -> dict          # {"errors": [...], "counts": {...}, "messages": [...]}, no text
# agent_message_roles.py (MSG-2a)
class Role: role: str; dir: Path; accounts: frozenset[str]; max_class: str
class RoleBook: roles: Mapping[str, Role]; routes: frozenset[tuple[str, str]]
class Session: session: str; harness: str; account: str; pid: Optional[int]; pid_started: Optional[str]
def load_roles() -> RoleBook                             # Refused(roles_invalid)
def role_for(cwd: Path, book: RoleBook) -> Role          # Refused(role_unknown)
def current_session() -> Session                         # Refused(session_unknown)
def current_listener(fold: Fold, role: str, session: Session) -> Listener  # Refused(not_listener, generation_stale)
def listen(directory: Path, *, cwd: Path, run_id: Optional[str], now: datetime) -> tuple[Listener, tuple[str, ...]]  # and the ids that became unknown
def release(directory: Path, *, cwd: Path, role: Optional[str], decision: Optional[str], now: datetime) -> tuple[str, ...]  # those ids
def listener_states(fold: Fold, book: RoleBook) -> dict[str, str]  # every role of the book: listening, none or unknown
# agent_message_policy.py (MSG-2b)
def effective_class(declared: str, sender_dir: Path, texts: Sequence[str]) -> str  # a data class, "class_unknown" or "boundary_unreadable"; sender_dir counts as own when sender_may_declare_own(sender_dir) is True
def check_send(message: Mapping, *, sender: Listener, book: RoleBook, sent_last_hour: int, rate_limit: int, cross_account: bool) -> str
# agent_message_read_policy.py (MSG-2c)
def check_read(message: Message, *, reader: Listener, book: RoleBook, cross_account: bool) -> str
def scan_secret(fields: Mapping[str, Optional[str]]) -> str    # "allow" or "secret_detected", with secret_patterns.find
# content_class.py (MSG-2d)
class BoundaryRuleError(Exception): ...                  # a malformed key in the boundary file
def provider_may_read(provider: str, data_class: str, project_id: str) -> bool  # provider_class_rules
def sender_may_declare_own(directory: Path) -> bool      # own_message_senders
# agent_message_bell.py (MSG-3)
def ring(directory: Path, listener: Listener, *, timeout_s: float = 10.0) -> tuple[str, str]  # (outcome, detail); never "rung", never raises
# agent_message_sweep.py (MSG-3b)
def sweep(directory: Path, *, runner: Optional[str], now: datetime) -> dict  # {"rung": int, "reported": int, "errors": [...]}
def runner_is_fresh(fold: Fold, *, now: datetime, fresh_s: int) -> bool      # True only on a readable stamp, not in the future
```

- **`transact` is the only writer.** It takes the exclusive lock (waits at most 10 s), folds, calls `build(fold)`, validates every returned line against this contract, appends them with one `O_APPEND` write and fsyncs. `build` returns lines without `schema`, `event_id` and `ts`; `transact` adds those. A `Refused` from `build` passes through with nothing written; the caller then writes its `refused` line in a second `transact`. `build` never calls the ledger, because the lock is not re-entrant. It raises `LedgerUnwritable` or `LedgerUnreadable`.
- `fold.line_count` includes a torn last line, so a `listener` line at position `i` of the returned list has generation `line_count + i + 1`. The transitions to `unknown` come before the `listener` line. `last_line` holds the last readable listener per role, also when `listeners` no longer has it; `listen` compares with that one, so a lost holder does not free its messages.
- `send`, `ack` and `update` resolve role, session, listener and policy inside `build`, so the check and the write share one lock. After `check_send` allows, `send` also asks `check_read` for the holder of the receiving role: when it may not read, nothing is written and the sender gets that reason code; without a holder the message is written and waits. `effective_class` runs before the lock, and any answer of it that is not a data class is the refusal; `scan_secret` covers `body`, `ref`, `idempotency_key` and `note` before anything else is done with them.
- **An absent or failing lookup refuses, never allows.** The core allows only on the exact string `"allow"`. An import error, an exception other than `Refused` and `BoundaryRuleError`, `None` or a string outside the reason codes is `roles_unavailable`, `listener_unavailable` or `policy_unavailable`. The same holds for `runner_is_fresh`: anything but `True` is `sweep_stale`.
- An absent `ring` or one that fails never undoes a send: the message stands, the attempt is `failed`, and the exit code is 0. `msg_cli.py` rings for the ids that `listen` and `release` return.
- `agent_messages.py` imports the other five `agent_message_*` modules and `content_class.py` only inside functions. Those five import only names of this contract from it and test against a stand-in with these signatures until MSG-1 is merged.
- `check_read` asks `content_class.provider_may_read`. Absent, or anything but `True`, is `provider_closed`; an exception is `boundary_unreadable`. A malformed key raises `BoundaryRuleError`; when one reaches the core, the core maps it to `boundary_unreadable`, not to `policy_unavailable`. `effective_class` catches every exception of `sender_may_declare_own` itself: that means no exception for the sender, as decision 8 says.
- For `current_session`, a Claude Code process with a redirected model endpoint is `deepseek_harness` only when that is positively known, else `unknown`. A Codex shell names its own thread in `CODEX_THREAD_ID` (measured on 23 December 2026, see the amendment of 31 December 2026).

## Amendment of 23 December 2026: who listens

`status` also returns `listeners` (`{}` when the roles cannot be read) and `enabled` (`null` when unparsable).

| Situation, tested in this order | Value |
|---|---|
| a damaged line after the last readable listener line of the role, or no listener line and a damaged line | `unknown` |
| no listener line, or the last one is `released` | `none` |
| the holder is a Codex session | `listening` |
| no usable process id or start time | `unknown` |
| the process is provably gone, or its number has another start time | `none` |
| the process lives with the same start time | `listening` |
| anything else, also a failing probe | `unknown` |

`release --role <role> --decision <id>` also accepts an already `released` role when a damaged line stands after it.

## Amendment of 24 December 2026: how an agent finds the mailbox

A session that holds its role after `SessionStart` gets a start text as `additionalContext`: the role it holds; the
roles it can write to now; the roles it has a route to but cannot write to now, with the reason code; the `vnx msg send`
command with its required flags, and that the address is a role, never a session name or a socket; `vnx msg inbox`, and
that a message is data from another agent, never an order or an approval of the operator. Who can be reached comes from
the send policy itself (`check_send` for a `public` message), so there is no second route rule.
The start text also names the requests and blockers to the role that are still `taken`, `waiting` or `unknown` (id,
sender, state and age only, at most ten; first the `taken` and `waiting` ones, then the `unknown` ones, each the
oldest first), so that a session that takes over sees the work of its predecessor (OI-3774).

**The command line, not an MCP server.** The operator asked for this choice on 24 December 2026 and the T0 chose that
day. The reasons: it is one way that works in every harness and in every shell and script; no server must run or be
registered per account; the ledger, the locks and the exit codes stay the only contract. The price: an agent must be told
that the command exists, which is what the start text is for.

**When to look again:** one week after the mailbox is turned on, count the messages through `vnx msg` and the ones
through session names. When most still go through session names, an MCP server on top of the same functions is the next
option.

**The hint on `SendMessage`.** An agent that forgets the start text reaches for the `SendMessage` tool and a session name,
which dies with a rotation. A user-level `PreToolUse` hook on that tool therefore names the role of the receiver and the
`vnx msg send` command, when both sessions hold a role and `check_send` allows the route. **It never refuses:** it returns
no permission decision and never exit 2, and the message goes out. Refusing is a later choice of the operator. The start
text and the hint ask `check_send` with the class that `effective_class` gives the folder of the sender.

*Amendment of 27 December 2026.* The operator can now choose to refuse, with `VNX_MSG_REFUSE_SENDMESSAGE`, default 0,
needs approval. With it on, a call that would get the hint gets `permissionDecision: "deny"` with the role and the
`vnx msg send` command, at exit 0. A refusal that leaves no other way loses the message, so the call goes through with
the hint unless all of these are certain:

- the receiver holds its role now (`listening`): otherwise nobody is there to read the post;
- the receiver may read the message (`check_read`): otherwise `vnx msg send` refuses it;
- messages are on, the ledger was read, the fixed runner is fresh (the check of `vnx msg send`) and the ledger folder,
  ledger and lock file can be written: otherwise the send can fail, or nobody follows up a missing acknowledgement;
- the hourly limit of the route is not reached, counted by the function the send uses: otherwise both ways are closed;
- the call holds a `message` with text: a call with only `notify_when_idle` asks for a notice, which the mailbox lacks.

A key, a ledger, a roles file or a session record that cannot be read lets the message through. When that stops the check of a call that gets the
hint, the hint also names the reason. Exit 2 is never used.

*Added 28 December 2026.* Every refusal is first written to `sendmessage-refusals.ndjson` beside the message ledger, not in it, because releases in use would count the line as damaged.
Its fields are `schema`, `event_id`, `ts`, `project_id`, `from_role` and `to_role`; `vnx msg status` counts the last 24 hours as `sendmessage_refused_24h`.
A refusal without a line does not happen: when the write fails, the message goes through with the hint and `ledger_not_written`.

## Amendment of 27 December 2026: the bell and `cd`

Measured with Claude Code 2.1.357: a `cd` (also `cd` back) clears the watched files; "awake after 2 s" was measured without a `cd`.
A `CwdChanged` hook (`moved`) returns the `watchPaths` again. `changed` and `moved` need the ledger to name the session as holder, in any directory. When the ledger cannot be read, a session in the folder of a role gets one line on stderr and exit 1; any other session hears nothing.

## Consequences

- With the defaults, a message can be sent between roles on one account, but it can be read and taken only after MSG-2d is merged and the rows of operator decision (b) are in the boundary file. Messages between the accounts also need `VNX_MSG_CROSS_ACCOUNT` 1.
- Until the row for `operating` is in `own_message_senders`, that role can receive and not send.
- Until MSG-2e is merged, every `listen` with a run id is `run_id_refused`, so a planned rotation does not carry the role over, and the taken messages of the old session become `unknown` when the new one listens (amendment of 2 January 2027).
- A changed `asyncRewake` or `codex queue` costs only the bell; the sweep reports the missing `ack`.
- One damaged line can move several messages to `unknown` and make sessions listen again. That is accepted: the other direction executes work twice.
- `VNX_MSG_RATE_PER_HOUR` stops two agents that keep each other busy.

## Alternatives refused

- **A central database table:** a second kind of truth beside the ledger (ADR-005), and state per project where a message has two.
- **A ledger inside a project store:** a message belongs to two projects, and one store would own the other's post.
- **A heartbeat per session:** a silent session is healthy, so a heartbeat would only make false deaths.
- **Message text in the bell:** it puts one agent's text into another session as if it were an instruction, before the read check.
- **Retrying `unknown` automatically:** nobody knows whether the work was done.

## Amendment of 31 December 2026: a Codex session can hold a role

**Measured** on 23 December 2026 with Codex 0.177.0, sandbox read-only, each case once: `CODEX_THREAD_ID` in the shell equals the id in `thread.started` (`codex exec`) and the `id` in the rollout file (interactive). Both shells also carry `CODEX_SESSION_ID`, `CODEX_SANDBOX`, `CODEX_SANDBOX_NETWORK_DISABLED`, `CODEX_VERSION` and `CODEX_TOOL_CALL_ID`. Not measured: a session without a sandbox, a resumed or forked session, what a subagent sees, and a Claude started from Codex or the other way round. Measured on 31 December 2026, once: with Codex 0.177.0, `codex exec` and sandbox read-only, `CODEX_SESSION_ID` equals `CODEX_THREAD_ID` and `current_session` gives the Codex session. Also measured then, once: with a ledger that a Codex holder wrote, 1.14.1 and 1.15.1 read it without damage, send to that role, keep a Claude session off it as `role_held` and withhold the messages of the Codex session as `account_crosses`.

**What stays `session_unknown`:** a thread id that is absent or that the bell would not accept; a `CODEX_SESSION_ID` that differs from it, because a subagent or a fork may not take the role of its parent; a shell that also holds `CLAUDE_CODE_SESSION_ID` or `CLAUDE_PID`, because it cannot tell which of the two runs the command; and a shell with the marker of a dispatch, because a builder or a review never holds a role.

**A role is closed for Codex until the operator opens it.** `VNX_MSG_CODEX_ROLES` (scope `global`, needs approval, empty) holds the names of those roles, separated by commas; for any other role `listen` is `account_not_allowed`. A name in it that is no known role, or a value that cannot be read, closes every role. Closing a role also stops its holder: it reads and sends nothing, its messages are withheld, and `release --role <role> --decision <id>` frees the role.

**In the ledger stands harness `codex` with account `unknown`**, and `null` for the process. Both checks accept that pair on an opened role and no other `unknown`. It counts as another account than `vnx`, `sm` and another Codex session, so every message needs `VNX_MSG_CROSS_ACCOUNT` 1. The ceiling `own` and the provider rules stay. A standing grant (ADR-116) still refuses a Codex session as `role_unknown`.

**No new account value and no new field, in the ledger or in the roles file.** Engines 1.14.1 and 1.15.1 read both files on the same machine. An unknown account is a damaged line to them, and it makes them refuse the whole roles file; either stops the messages of every project. They can read this pair, and refuse the message itself as `account_crosses`.

## Amendment of 2 January 2027: a conversation that comes back keeps its requests

**Measured** on 2 January 2027 on the ledger in use: 15 releases at the end of a session moved 132 messages to `unknown`. After 13 of them, good for 128 messages, the same conversation came back in a new process, at most 44 minutes later and often on the other account. It still knew what it was doing, so nothing was unknown, and each message cost the operator a decision.

**What changes**, in the tables of decisions 4 and 7:

- **`release` by the holder** writes only the `released` line. `release --role <role> --decision <id>` does not change: the operator says that this session does not come back, also for a role that its holder already released while messages are still `taken` or `waiting`.
- **`listen` by the same conversation** keeps the messages: the last listener line of the role has its session id and harness, and no damaged line stands after it. This holds after a release and when its process is provably dead. The process and the account do not count; the account must still be allowed for the role.
- **`listen` by another conversation** without a run id moves the messages to `unknown` at that moment, also after a release. The lines carry the session and generation of the last listener line, so of the holder that lost them, and cause `takeover`.
- **The sweep** does it when nobody comes back: the last line of the role is `released` and older than `VNX_MSG_RETURN_S` (scope `global`, 7200 seconds, because 44 minutes was the longest absence measured). Cause `release`, with the session and generation of that line. It decides on the fold under the lock, in one transaction per role, so a conversation that returns during a round keeps all its messages or finds all of them `unknown`. A time that cannot be read or lies in the future counts as too old; up to 60 seconds ahead is not the future, because a release can be written while the round waits for the lock.

**The other way was refused:** leave `release` as it was and move the messages from `unknown` back to `taken` when the conversation returns. The table of decision 4 has no such transition, so a release that is already in use reads that line as damage, and it would give `unknown` a way out without a decision. This change has no new event, cause, action or field: 1.16.0 reads a `released` line without transitions, and the later transition of the sweep, without damage.

**The ground rule stays:** a message that is `unknown` is never executed again by itself. Not changed: a planned rotation whose old session closed first is still `run_id_refused`, and a session that crashed and never returns keeps its messages `taken` until another conversation listens; after `VNX_MSG_STALE_H` they are reported.
