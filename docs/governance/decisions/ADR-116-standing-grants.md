# ADR-116 - A standing grant is one answered proposal that expires, counts and never widens

**Status:** Proposed 2026-12-23 (track `standing-grant`, SG-0, dispatch `dlv-d94877c57775`). Accepted when it merges.
**Date:** 2026-12-23
**Decided by:** the plan of track `standing-grant`, approved by the operator on 2026-12-23 (B-20261223-0f2dd3a6), with 14 days as the default life of a grant and 30 days as the limit. What he did not decide stands under `Open decisions`.
**Cross-refs:** ADR-005, ADR-007, ADR-056, ADR-075, ADR-088 and ADR-115, see `Relation to other ADRs`; also ADR-063 (unknown is never zero), ADR-076 (operator queue), ADR-087 (configuration), ADR-096 (predecessors), ADR-100 (builder sandbox).

**Deterministic or model.** Everything here is deterministic: a schema, a hash, a fold, a closed list of actions, fixed codes. No model decides whether something is granted. The one model is the agent that asks for a use.

## Context

Every next step of an approved plan asks the operator for a yes again, or leans on a sentence in a memory file. That sentence has no end date, no plan version and no count, and taking it back means finding every place where it stands.

Checked in the code of 2026-12-23:

- `vnx inbox` records an answer in the operator's words (`operator_queue_ask.answer`) and refuses a second answer on the same point. It knows no `grant:` reference.
- A T0 may promote under ADR-056, or under the project key `VNX_T0_PROMOTION_MANDATE`. Neither has an end date, a maximum or a fixed plan version.
- `vnx msg` knows which session holds a role (`role_for` and `current_listener` in `scripts/lib/agent_message_roles.py`).

## Decision

**1. A grant is one proposal that the operator answered, and it covers exactly that proposal.** The ledger is `standing_grants.ndjson` in the state directory of the project, with the lock file `standing_grants.ndjson.lock` beside it. It is append-only, written under `flock` and fsynced. The state always follows from the lines; there is no second file with a state.

| Field of a proposal | Rule |
|---|---|
| `schema` | `standing_grant_proposal/1` |
| `project_id` | one: the project whose store holds the ledger and whose checkout the action uses |
| `holder_role` | one: `<project_id>/<role>` as in ADR-115. For `next_plan_task` its project is `project_id`; for `read_only_measurement` it may be another |
| `action` | `next_plan_task` or `read_only_measurement` |
| `scope_ref` | the plan or the list: a file inside the project checkout, relative to its root, after resolving |
| `scope_sha256` | sha256 over the bytes of that file at `propose` |
| `items` | in full, at least one, ids unique; see decision 2 |
| `expires_at` | required in the line. `propose` fills in 14 days when the caller gives none; at most 30 days after `propose` |
| `max_uses` | required, from 1 to the number of executions that `items` allows |

- **Canonical form.** `proposal_sha256` is the sha256, as 64 lower-case hex, over the JSON object with exactly these nine fields: keys sorted at every level, separators `,` and `:` without spaces, UTF-8 without ASCII escaping or BOM, no newline at the end, list order kept, strings not normalised. Numbers are integers; a float, `null`, boolean or unknown key is refused. Times are UTC as `YYYY-MM-DDTHH:MM:SSZ`.
- **`vnx grant propose`** writes `proposed` and then opens one point with bron `besluit` and reference `grant:<proposal_sha256>`. The question is made from the proposal: `Standing grant: may <holder_role> do <action> on <scope_ref>, <n> items, until <expires_at>, at most <max_uses> uses?` The copy block is `grant <first 12 hex of proposal_sha256> accept`. No option sets either text. A question over the 200 characters of the queue is refused, never cut off. `vnx grant show <proposal_sha256>` prints every item, so the operator can read what the number stands for.
- **`vnx grant accept <point_id>`** writes `granted` only when all of this holds: the point has bron `besluit` and a `grant:` reference; that hash belongs to a `proposed` line and is computed again from its fields; question and copy block of the point equal the ones computed now; there is exactly one `answer` line and its text equals the copy block, character for character; the point was presented on a channel other than `cli` before the answer; `expires_at` lies ahead. Any other answer gives no grant, and one changed character in the proposal gives no grant.
- **Recording the answer** goes through `vnx inbox answer`. For a `grant:` point it also requires the actor class `operator` or `t0` (`operator_queue_grant.check_actor`) and the presentation, so a refused answer leaves the point open.
- **The caller's role** is `role_for(cwd, load_roles())`, and the session must be its `current_listener`. An unregistered folder, another session, an unreadable message ledger or any exception is `role_unknown`. `propose` and `run` need a role. `accept` gets its authority from the point alone; it records the role, or `null`.

**2. Two actions, one execution path each.**

*`next_plan_task`.* An item is `{"id": "<deliverable id>"}` and counts once. VNX promotes that deliverable and runs `vnx dispatch <id>` without any other argument, so no override, refire or gate option can be passed. It never merges, never skips a gate and never takes a deliverable outside `items`. An id that `vnx dispatch` reads as a word of its own (`stage`, `cancel`) is `input_invalid`.

- It needs a deliverable of this project in state `proposed` or `ready`, a staged spec and no receipt yet; else `run` stops with `not_startable`, after the checks of decision 4, and claims nothing. In state `ready` the promotion is skipped.
- Every hard finding of `deliverable_predecessor_gate.assess` is `predecessor_open`, also `predecessor_unknown`. That function returns no finding when the dependency table is absent; here an absent table is `predecessor_open`.
- The plan-first lock and the ban on learning and dreaming outcomes stay as they are. The actor class must be `t0`, else `role_unknown`.

*`read_only_measurement`.* An item is `{"id", "argv", "times", "timeout_s"}`: the whole command as a list, how often it may run (at least 1) and its limit in seconds (1 to 600). VNX starts it literally, without a shell, in the project root, with stdin closed and an environment of only `PATH=/usr/bin:/bin` and `LC_ALL=C`. At the time limit the process group is killed. The caller chooses an id and a sequence number, never an argument.

`argv[0]` is a bare name from this list, looked up only in `/usr/bin` and `/bin`:

| Program | Why it is on the list | Exit codes that count as measured |
|---|---|---|
| `ls` | names, sizes and times of files | 0 |
| `stat` | the metadata of one file | 0 |
| `wc` | counts lines and bytes | 0 |
| `du` | size of a folder | 0 |
| `df` | free space of a disk | 0 |
| `grep` | counts or finds lines | 0, and 1: measured, no line matched |

None of them has an option that writes a file or starts a program; the man pages on macOS 27 were read for this, and the GNU manuals (coreutils 9.12, grep 3.12) on 2026-12-23. Not on the list: `git` (`--output`, pagers, external diff), `find` (`-exec`, `-delete`), `sort` (`-o`), `uniq` (a second argument is written), `sed`, `awk`, `tee`, `env`, `xargs`, every interpreter, and `vnx` itself. An argument that starts with `--files0-from` is refused, because it reads paths that nobody approved; for `wc` and `du` also an option name (the part before `=`) that shortens it, from `--f` on, and for all six programs one that is `--libxo` (it can load an encoder) or shortens it, from `--li` on. **`ls`, `du` and `grep` name their path after `--`:** at least one argument follows it for `ls` and `du`, and at least two for `grep` (the pattern, or a path when `-e` or `-f` gave the pattern, and a path). No argument after the first `--` starts with `-`, because that `--` can itself be the value of an option (`du -I -- -h`). Anything else is `input_invalid`: without a named path these programs read the current folder, and the value of an option can look like a path (`grep -r docs`, `du -I docs`).

*What has no execution path cannot happen through a grant:* merges, migrations, keys, rights, timers, deployments, deletion, cost and everything that leaves the machine. Extending either list takes an amendment to this ADR and its own execution path.

**A measurement is not a sandbox.** A program that can write still can. That is why `items` holds the whole command and the operator approves it as it stands.

**3. Use: check, claim, execute, write.** `vnx grant run <grant_id> --item <id> [--seq <n>]` does all of it; the agent does nothing else.

1. The folder walk of decision 8, before the lock. Then under the lock: the checks of decision 4 and `claimed` with the execution number, the process id and its start time.
2. Outside the lock: look once more whether the grant is revoked, then execute.
3. Under the lock: `use_result` with `done` or `failed`, the exit code and a reference.

- **Each item once.** The key of a use is grant, item and sequence number. A second call starts nothing and returns the existing outcome or `in_progress`, also after expiry or revocation. `--seq` runs from 1 to `times`; it is required when `times` is above 1 and is 1 otherwise.
- **`unknown`.** A claim without an outcome whose process is positively gone, or whose number now belongs to a process with another start time, is `unknown`. A process that cannot be read counts as alive. VNX never runs that item again by itself.
- **`vnx grant sync`** settles open claims whose process is gone. For `next_plan_task` it first looks whether the door knows the dispatch (`dispatch_id_use.has_receipt`, which also sees the start line; a damaged line proves nothing here). If so it writes `done` with reason `door_knows`: handed over, not merged. If not, or when that cannot be read, the use stays `unknown`. A state `proposed` or `ready` proves nothing, because every deliverable has one. A measurement stays `unknown`.
- **A claim counts for `max_uses`**, also when it fails or stays `unknown`.
- `done` for `next_plan_task` means that the door ended with exit 0. Whether the work is good is for the review gates.

**4. Refusals of `run`.** Tested in this order; the first that applies is the answer, and none of them claims.

| # | Code | When | Exit |
|---|---|---|---|
| 1 | `disabled` | the switch of decision 9 is not positively on | 6 |
| 2 | `role_unknown` | the caller's role cannot be determined | 3 |
| 3 | `ledger_unreadable` | the ledger cannot be read, or holds one invalid line | 5 |
| 4 | `unknown_grant` | no `granted` line with this id | 3 |
| 5 | `wrong_role` | the role is known and is not `holder_role` | 3 |
| 6 | `item_not_in_scope` | the id or sequence number is not in `items` | 3 |
| - | (no refusal) | this use was claimed before: return its outcome | see below |
| 7 | `restricted_path`, `boundary_unreadable` | the path check of decision 8, with the walk below folders, no longer passes | 3 |
| 8 | `revoked` | there is a `revoked` line | 3 |
| 9 | `expired` | now is `expires_at` or later | 3 |
| 10 | `max_uses_reached` | the number of claims equals `max_uses` | 3 |
| 11 | `scope_changed` | the file of `scope_ref` is missing, unreadable or has another hash | 3 |
| 12 | `predecessor_open` | see decision 2 | 3 |

The path check counts after the lookup of an earlier claim, so a recorded outcome stays readable. The code is the first word on stderr.

| Exit | Meaning |
|---|---|
| 0 | done, also a repeated call whose outcome is `done` |
| 1 | unexpected error; nothing may be assumed |
| 2 | wrong input; the codes of `propose` and `accept` below, and `not_startable` |
| 3, 5, 6 | refused, as in the table |
| 4 | `ledger_unwritable`: the ledger could not be written or locked. Before the claim nothing ran; after it the use stays open |
| 7 | the use ended as `failed` |
| 8 | `in_progress` |
| 9 | `unknown` |

`propose` and `accept` have codes of their own, all exit 2: `input_invalid`, `config_invalid`, `program_not_allowed`, `secret_detected`, `restricted_path`, `boundary_unreadable`, `point_exists`, `point_unknown`, `not_answered`, `not_presented`, `answer_differs`, `question_differs`. They also use `role_unknown`, `expired` and `ledger_unreadable` with the exit code of the table. For `run`, `restricted_path` and `boundary_unreadable` have exit 3.

**5. Taking back.** `vnx grant revoke <grant_id> --reason <text>` works at once and anyone may do it, also without a role and with the switch off. **The claim is the boundary:** after the `revoked` line there is no new claim. A grant that is revoked between claim and start gives `failed` with reason `revoked_before_start`. What already runs finishes, and `revoke` prints every open claim. A second `revoke` changes nothing. There is no extension and no way back: that is a new proposal with a new answer.

**6. Recovery.** The grant id is `G-` plus the first 16 hex of the sha256 over the canonical JSON list `[project_id, point_id]`, so `accept` twice gives the same grant.

| Break | What is seen | Way on |
|---|---|---|
| after `proposed`, before the point | `proposed_not_asked` | `sync` opens the point; its id is fixed, so never two |
| after the answer, before `granted` | `answered_not_accepted` | `accept` |
| after the claim, before the outcome | `in_progress`, later `unknown` | `sync` |
| during the write of a line | a half last line | the next writer closes it with a newline |
| a line that is not valid | `ledger_unreadable` on every call | the operator sets the file aside |

- A half last line that is complete JSON only missed its newline and counts. Any other line that cannot be read makes the whole ledger `ledger_unreadable`, because the lost line may have been a revocation. No line is skipped and nothing is repaired.
- **Setting the file aside ends every grant.** With a new ledger each grant has to be asked again. `propose` refuses with `point_exists` when the inbox already has the point of a proposal that the ledger does not know, so an old answer cannot revive a revoked grant.

**7. Visible.** `vnx grant report --since <date>` prints one line per use: time, role, action, item, grant, execution number, outcome and reference. An open claim is always shown, as `open` or `unknown`, also when it is older than the date. There are three different answers:

| Answer | When | Exit |
|---|---|---|
| `used <n> times` | the ledger is readable and holds claims since the date | 0 |
| `used 0 times` | the ledger is readable, covers the period and holds none | 0 |
| `not readable: <reason>` | the ledger or the inbox cannot be read, or the inbox holds a `grant:` point from before the first ledger line while the period starts before that line | 5 |

An absent ledger has no first line. It is `used 0 times` only when the inbox shows that no grant was ever asked.

**8. Personal data and secrets.**

- The ledger holds no output of a command: only exit code, duration and the path of the output file, `standing_grants_output/<grant_id>-<execution>.txt` in the state directory (mode 0600).
- `secret_patterns` runs over every text before it is written. A hit in a proposal refuses it with the name of the pattern, because a masked proposal would be another proposal. Every other text (the reason of `revoke`, an error text, the output) goes through `mask`. A secret in a reason therefore never stops a revocation. When masking fails, a fixed text takes its place.
- Output is held in memory up to 1 MiB, masked, and only then written. More is `failed` with `output_too_large`, never a cut-off file.
- **No client or personal path.** `propose` checks `scope_ref` and every argument: the whole argument, the part after `=`, and the part after a short option. Each is resolved against the project root and refused with `restricted_path` when `classify_path` gives `client` or `personal` or cannot read a project marker, when `classify_text` finds a restricted path, or when a client or personal root lies below it (`grep -r -- x /` reads those roots too). `run` repeats the check before the claim.
- **Also what lies below a folder.** `propose` and `run` walk every argument that is a folder. The current folder is never read unnamed, see the rule on `--` in decision 2. The walk follows every symlink, visits each real folder once, and applies the rules of the bullet above to every folder below it, and to the target of each link, before it enters it: a target that is `client` or `personal`, or that holds such a root below it, gives `restricted_path`. A link or folder that cannot be read, and a walk that takes longer than the `timeout_s` of the item, also give `restricted_path`. A broken link has no target and is skipped. The walk does not look at the options of the command: a list of options that follow links differs between the BSD and the GNU programs, so it would miss one. `run` walks before it takes the lock, so a revocation never waits for a walk.
- **The boundary file must be there and whole.** The check starts with `checked_boundary()` of `scripts/lib/review_read_deny.py`. It raises `ReadDenyUnavailable` for a damaged file, but returns `None` as data for an absent one; both are `boundary_unreadable`. `load_boundary` alone does not tell the two apart from no roots.

**9. On and off.** `VNX_STANDING_GRANTS_ENABLED`, default off. It is read only from the approved project row and the default, like `VNX_T0_PROMOTION_MANDATE`: no environment variable, override or global file turns it on, or an agent could do it. Only the exact value `1` is on; an unreadable store is off. While it is off every `run` refuses and all goes as today; the other commands work.

**Turning it on takes the operator's own yes, only for `vnx-dev`, after the end-to-end check of SG-3. The approval of the plan (B-20261223-0f2dd3a6) is not that yes, and neither is the merge of this ADR or of a build.**

**10. What this does not do.**

- All agents run as one macOS user. A process can change the file, or do the action outside `run`. The agent that records the operator's answer can be wrong or can invent it. The record prevents silent widening and makes use countable; **it does not stop a hostile process.**
- It does not check that `items` stand in the plan; the operator compares them. A grant fixes the plan version and the deliverable ids, not the text of a staged spec. The claim records the hash of that spec, so a later change is visible.
- The walk of decision 8 happens before the claim. A link that is made between the walk and the end of the command is not seen.
- It does not measure whether a grant was wise. `report` counts.

## Relation to other ADRs

| ADR | Relation |
|---|---|
| ADR-005 | this is a canonical ledger: the line comes first, and a correction is a new line. A refusal changes no state and writes no line here |
| ADR-007 | no database table, so no composite key. Every line carries `project_id`, and a line of another project makes the ledger unreadable |
| ADR-056 | adds a second exception to "Wie mag promoveren", for one named deliverable under a claim. ADR-056 lets the T0 promote on a track marked for it, without end date, maximum or fixed plan version; a grant holds for one plan version and expires. On a marked track, and under `VNX_T0_PROMOTION_MANDATE`, nothing changes. Its file is not edited |
| ADR-075 | the one pattern list and the rule to mask before writing. Its `cli_invocations.ndjson` keeps the exit code of each `vnx grant` call, so a refused call leaves a trace there |
| ADR-076 | a new reference form `grant:<64 hex>`, answered in the inbox. Its file is not edited |
| ADR-088 | the same idea, an answered inbox point as the source of an exception, and the same actor and presentation rule. There the grant is a field of the answer line; here it is a ledger of its own, because it is used more than once |
| ADR-115 | roles and sessions. "A message is never an approval" stays true: no message creates or widens a grant. As long as a session cannot hold a role in `vnx msg`, it cannot use a grant |

## Open decisions

- **Which roles start.** The plan advises the VNX T0 with `next_plan_task` and operating with `read_only_measurement`. The operator has not decided this. Until he answers a proposal for a role, that role has no grant.
- **When the switch goes on** (decision 9).

## Build contract

| Build | Owns | After |
|---|---|---|
| SG-1 | `scripts/lib/standing_grants.py`; `scripts/lib/standing_grant_scope.py` (what an item may be: programs and paths); the three keys in `scripts/lib/config_registry.py` | SG-0 |
| SG-2 | `scripts/grant_cli.py` with every command except `report`; **`bin/vnx`**, `scripts/lib/vnx_mode.py`, `docs/EXIT_CODES.md`; the `grant:` form in `scripts/lib/operator_queue_ask.py`; `promote_under_grant` in `scripts/planning_cli.py` | SG-1 |
| SG-3 | `report` in `scripts/grant_cli.py`, the end-to-end check | SG-2 |

Keys, all scope `project` with approval: `VNX_STANDING_GRANTS_ENABLED` 0, `VNX_STANDING_GRANTS_DEFAULT_DAYS` 14, `VNX_STANDING_GRANTS_MAX_DAYS` 30. The two numbers are read from the same two layers; a value that is no integer from 1, or a default above the limit, is `config_invalid`.

### Ledger lines

One JSON object per line in the canonical form of decision 1, so the keys are sorted; `null` is allowed only where the text says so. Every field shown is required and no other is allowed. **The hashes are shortened to 12 characters here; the real fields hold 64.**

```json
{"event":"proposed","project_id":"vnx-dev","proposal":{"action":"read_only_measurement","expires_at":"2027-01-06T12:00:00Z","holder_role":"operating/t0","items":[{"argv":["wc","-l","CHANGELOG.md"],"id":"ledger-lines","timeout_s":30,"times":3}],"max_uses":3,"project_id":"vnx-dev","schema":"standing_grant_proposal/1","scope_ref":"docs/measurements.md","scope_sha256":"a15caf9447dd"},"proposal_sha256":"a31c067de91e","proposed_by":"operating/t0","schema":"standing_grant/1","ts":"2026-12-23T12:00:00Z"}
{"accepted_by":"vnx-dev/t0","answered_at":"2026-12-23T12:55:00Z","event":"granted","grant_id":"G-d1e9c0f4b2ce492c","point_id":"eb6ae5e0b911d9b2","project_id":"vnx-dev","proposal_sha256":"a31c067de91e","recorded_by":"T0","schema":"standing_grant/1","ts":"2026-12-23T13:00:00Z"}
{"event":"claimed","execution":1,"grant_id":"G-d1e9c0f4b2ce492c","item_id":"ledger-lines","pid":4242,"pid_started":"Thu Dec 24 07:59:59 2026","project_id":"vnx-dev","role":"operating/t0","schema":"standing_grant/1","seq":1,"session":"77aa01fe","spec_sha256":null,"ts":"2026-12-24T08:00:00Z"}
{"duration_ms":12,"event":"use_result","execution":1,"exit_code":0,"grant_id":"G-d1e9c0f4b2ce492c","outcome":"done","project_id":"vnx-dev","reason":null,"reference":"standing_grants_output/G-d1e9c0f4b2ce492c-1.txt","schema":"standing_grant/1","ts":"2026-12-24T08:00:01Z","written_by":"run"}
{"event":"revoked","grant_id":"G-d1e9c0f4b2ce492c","project_id":"vnx-dev","reason":"The list is no longer needed.","revoked_by":null,"schema":"standing_grant/1","ts":"2026-12-25T09:00:00Z"}
```

- An item of `next_plan_task` is `{"id":"dlv-0a1b2c3d4e5f"}`. For that action `spec_sha256` is the hash of the staged spec; for a measurement it is `null`.
- `proposed_by`, `role` and `holder_role` are roles; `accepted_by` and `revoked_by` are a role or `null`. `recorded_by` is `vastgelegd_door` of the answer line.
- `execution` counts the claims of this grant from 1. `written_by` is `run` or `sync`.
- `reason` of a `use_result` is `null` for an ordinary `done`, else one of `door_knows`, `revoked_before_start`, `start_failed`, `timeout`, `output_too_large`, `nonzero_exit`, `promote_refused`, `door_failed`, `internal_error`. `exit_code` is `null` when nothing ended by itself.
- `reference` is `dispatch:<id>`, the path of the output file relative to the state directory, or `null`.

### Transitions

The table is complete. A line that asks for another transition is not valid, so it makes the ledger unreadable.

| Subject | From | To | Line | Needs |
|---|---|---|---|---|
| proposal | (none) | `proposed` | `proposed` | the hash matches the fields; not proposed before |
| proposal | `proposed` | `granted` | `granted` | the grant id matches project and point; once |
| grant | `granted` | `revoked` | `revoked` | once |
| grant | `granted` | `expired`, `used_up` | none, derived | the clock; the number of claims |
| use | (none) | `claimed` | `claimed` | grant not revoked, `ts` before `expires_at`, next execution number, at most `max_uses`, item and `seq` in `items` and not claimed before |
| use | `claimed` | `done`, `failed` | `use_result` | once; allowed after revocation and expiry |
| use | `claimed` | `unknown` | none, derived | the process is positively gone |

### Functions

`now` is an aware UTC `datetime`, `root` the checkout of the project. `Proposal`, `Grant` and `Execution` are frozen dataclasses with the field names of the lines.

```python
# scripts/lib/standing_grants.py (SG-1)
class GrantError(Exception): code: str                   # message already masked
class Refused(GrantError): ...                           # the codes of the table in decision 4; exit 3, 5 or 6
class InputRefused(GrantError): ...                      # exit 2
class LedgerUnwritable(GrantError): ...                  # exit 4
class Execution: ...; outcome: Optional[str]; fresh: bool  # fresh only for the call that wrote the claim
class Fold: proposals: Mapping[str, Proposal]; grants: Mapping[str, Grant]; executions: Mapping[tuple[str, int], Execution]; first_ts: Optional[datetime]
READ_ONLY_PROGRAMS: Mapping[str, frozenset[int]]         # standing_grant_scope.py: name -> exit codes that count as measured
def canonical(value: object) -> bytes                    # InputRefused(input_invalid)
def question(proposal: Proposal) -> str                  # InputRefused(input_invalid) above 200 characters
def copy_block(proposal_sha256: str) -> str              # raises nothing
def grant_id_for(project_id: str, point_id: str) -> str  # raises nothing
def enabled(project_id: str, state_dir: Path) -> bool    # never raises; every doubt is False
def caller(cwd: Path) -> tuple[str, str]                 # (role, session). Refused(role_unknown)
def read_fold(state_dir: Path, project_id: str) -> Fold  # shared lock. Refused(ledger_unreadable). No file: an empty Fold
def check_paths(root: Path, scope_ref: str, items: Sequence[Mapping]) -> None  # with the walk below folders. InputRefused(restricted_path, boundary_unreadable); claim raises Refused with the same code
def propose(state_dir: Path, *, project_id: str, holder_role: str, action: str, scope_ref: str, items: Sequence[Mapping], max_uses: int, expires_at: Optional[datetime], root: Path, cwd: Path, now: datetime) -> Proposal  # same proposal: the existing one. Refused, InputRefused, LedgerUnwritable
def accept(state_dir: Path, project_id: str, point_id: str, *, accepted_by: Optional[str], now: datetime) -> Grant  # same three
def claim(state_dir: Path, project_id: str, grant_id: str, item_id: str, seq: int, *, root: Path, cwd: Path, now: datetime) -> Execution  # new or existing; same three
def is_revoked(state_dir: Path, project_id: str, grant_id: str) -> bool  # Refused(ledger_unreadable): the caller then does not start
def record_result(state_dir: Path, project_id: str, grant_id: str, execution: int, *, outcome: str, reason: Optional[str], exit_code: Optional[int], duration_ms: Optional[int], reference: Optional[str], written_by: str, now: datetime) -> Execution  # an existing outcome is returned, never replaced. Refused, InputRefused(input_invalid), LedgerUnwritable
def revoke(state_dir: Path, project_id: str, grant_id: str, *, reason: str, revoked_by: Optional[str], now: datetime) -> tuple[Grant, tuple[Execution, ...]]  # and the open claims. Refused(ledger_unreadable, unknown_grant), InputRefused(input_invalid) on revoked_by, LedgerUnwritable
def state_of(execution: Execution) -> str                # done, failed, in_progress or unknown; never raises
# scripts/grant_cli.py (SG-2)
def run_measurement(item: Mapping, *, root: Path, output: Path) -> dict  # the result fields of record_result; never raises
def run_plan_task(deliverable_id: str, *, grant_id: str, execution: int, project_id: str, state_dir: Path, root: Path) -> dict  # the same
def sync(state_dir: Path, project_id: str, *, now: datetime) -> dict  # {"opened": [...], "settled": [...], "unknown": [...]}. Refused, LedgerUnwritable
def main(argv: Optional[Sequence[str]] = None) -> int    # the exit codes of decision 4
# scripts/grant_cli.py (SG-3)
def report(state_dir: Path, project_id: str, *, since: datetime, now: datetime) -> dict  # {"answer": "used" | "zero" | "not_readable", "reason", "uses", "open"}; never raises
# scripts/planning_cli.py (SG-2)
def promote_under_grant(state_dir: Path, project_id: str, dispatch_id: str, *, grant_id: str, execution: int) -> Optional[str]  # the refusal, None when promoted
```

- One private writer in SG-1 takes the exclusive lock (waits at most 10 s), folds, checks, validates the new line against the transition table, appends with `O_APPEND` and fsyncs file and directory. No other module writes this file. A symlinked or foreign-owned ledger is unreadable.
- `accept` reads the inbox with `operator_queue.read_lines`; `propose` looks there for `point_exists`. Neither writes the inbox. `propose` in SG-1 writes the line; the command of SG-2 opens the point with `operator_queue_ask.ask`.
- `promote_under_grant` shares the body of `cmd_deliverable_promote` with every check in it. Only the mandate check is replaced: it reads the ledger itself and refuses unless this execution is an open claim of the calling process for exactly this deliverable. The event `deliverable_promoted` carries `metadata.standing_grant` with grant id and execution. `vnx deliverable promote` gets no new option.
- A `grant:` point closes as `beantwoord` on any answer and as `vervallen` when `expires_at` passed without one. An unreadable ledger is `unknown`.
- Between claim and result every exception becomes `failed` with `internal_error`. When that line cannot be written either, the claim stays open and exit is 4.

### The test that proves each goal

All tests use `tmp_path`, a stand-in home and invented content. Each branch that lets something through gets a case with the evidence missing, `None`, malformed and unknown, and stays refused.

| Goal | Build | Test |
|---|---|---|
| no grant without the operator's answer on this proposal | SG-1 | `accept` without an answer, with another answer, with a space added, without a presentation, on the point of another proposal, and with one character changed in each field in turn: no `granted` line |
| | SG-2 | `vnx inbox answer` on a `grant:` point refuses the classes `worker` and `unknown`, and the point stays open |
| no silent widening | SG-1 | changed plan file, role, item, use `max_uses` + 1, the second of `expires_at`, 31 days: each its own code and no claim. A hand-written second `granted` line, or a claim above the maximum, makes the ledger unreadable |
| only the two paths | SG-1 | a third action, each program outside the list, a path as `argv[0]` and `--files0-from` are refused. `grep -r docs`, `grep -r -- docs`, `grep -r -f patterns.txt`, `du -I docs` and `du -I -- -h` give `input_invalid` |
| | SG-2 | the started `argv` equals the item, also with `;`, `$(...)` and `*` in an argument; a key in the caller's environment is absent in the child; the door gets exactly `dispatch <id>`; a deliverable outside `items` stays `proposed` |
| one execution per item | SG-2 | twenty processes run one item at the same time: one claim, one start, nineteen times the outcome or `in_progress`. The same with twenty items and `max_uses` 5: five starts |
| revoking before and after the claim | SG-2 | before: `revoked` and no claim. Between claim and start: `revoked_before_start` and no child. During: the child finishes and `revoke` names it |
| recovery at each break | SG-2 | the process is killed at each row of decision 6; the next call gives the state in that table, and no item starts twice |
| no secret and no client path | SG-1 | a fake secret, built at run time, in each field; an invented client root as argument, after `=`, after a short option, through a symlink, and as a folder above it; a folder in the project with a symlink to a folder that holds a symlink to a restricted root: `restricted_path` at `propose` and at `run` (`claim`); boundary file absent, damaged and without `client_roots` |
| | SG-2 | a fake secret in output, error text and reason is in no file; the revocation still stands |
| a failure does not look like zero | SG-3 | ledger absent with and without a `grant:` point, unreadable, half a line, inbox unreadable: `used 0 times` only for the first case without a point. A `grep` without a match is `done` with exit code 1, a missing file is `failed` |
| the whole chain | SG-3 | propose, present, answer, accept, run, revoke and report through `bin/vnx` in a scratch project, once per action. Off: `run` refuses with `disabled` and the ledger stays byte for byte equal |

## Consequences

- One answer covers a series of steps, and a revocation is one command.
- A changed plan file ends the use of its grant, also for a corrected typing error. That is accepted: the other direction widens in silence.
- One damaged line stops every grant of the project until the operator acts.
- A door that runs for hours keeps `run` open that long. When the calling session ends first, the use becomes `unknown` and `sync` settles it.
- A folder with an unreadable part cannot be measured: the walk refuses it with `restricted_path`, also when `du` would print a number.

## Alternatives refused

- **A sentence in a memory or role file:** no end date, version or count; that is the problem itself.
- **A wider `VNX_T0_PROMOTION_MANDATE`:** it is one switch for every track, and it knows no measurement.
- **A field on the inbox answer, as in ADR-088:** claims and outcomes would then live in the operator queue, and one unreadable claim would close the whole inbox.
- **A database table:** a second kind of truth beside the ledger, with a migration.
- **Skipping a damaged line:** the skipped line may be the revocation.
- **A general command with a filter on dangerous options:** such a filter misses the option nobody thought of. A short list plus the literal command does not.
