# ADR-121 - The overview of agents reads session files, keeps pointers and never text

**Status:** Proposed 2026-12-24 (track `agent-overview`, AV-1, dispatch `dlv-8e6fbae23661`). Accepted when it merges.
**Date:** 2026-12-24
**Decided by:** the T0, on the operator's question which answers of his agents he has not read.
**Cross-refs:** ADR-005 (append-only ledger), ADR-007 (`project_id`; no central table here), ADR-063 (unknown is never zero), ADR-072 (steering reads typed prompts of bound folders; unchanged), ADR-076 (operator inbox), ADR-090 (account slots), ADR-115 (messages, the sweep and the roles file), ADR-117 (content boundary).

**Deterministic or model.** Everything here is deterministic: a parser per harness, markers, a key, a lock, a fold and closed code sets. No model takes part. What the rules cannot decide is `unknown`.

## Context

The operator works with ten or more agents at once. He asks one something, goes to another window, and later scrolls back to find the answer. Nothing shows which answers he has not read. Four builds follow (the commands, an adapter for each of two harnesses, a page), and all need the same answers first: what one turn is, what counts as typed by a person, what "read" means, and what may leave the machine.

Checked in the code of 2026-12-24. No real session file was opened for this ADR.

- **Session files.** `locate_session_transcript` (`scripts/lib/token_harvest.py`) finds one file by session id: `<projects dir>/*/<session_id>.jsonl`, under `~/.claude/projects` and the harness folders in the data root. Its `CLAUDE_HARNESS_PROVIDERS` holds the Claude family only. It reads the `usage` of assistant messages, not turns, and it does not list sessions.
- **Typed or not.** `classify_line` (`scripts/lib/operator_steering_source.py`) already knows which `user` lines nobody typed: `isMeta`, a compact summary, a tool result, a system tag, a rotation prompt. Whatever is left it calls an operator prompt, and it drops every slash command as a system tag. Decision 3 needs the opposite default.
- **End of a turn.** `ends_turn` (`scripts/lib/t0_rotation_delivery.py`) recognises the `system` line `turn_duration`, or an interrupt. The header of that module says that a line typed while a turn runs is no `user` record but a `queue-operation`.
- **From a folder to a role.** `role_for` (`scripts/lib/agent_message_roles.py`) takes the role with the longest registered folder that contains the given folder, and refuses with `role_unknown` when there is none.
- **The five-minute sweep** is `vnx msg sweep`: `_sweep` in `scripts/msg_cli.py` calls `sweep` in `scripts/lib/agent_message_sweep.py`. Its timer lives outside this repository (ADR-115 decision 13).
- **Codex.** The only reader of its session files is `scripts/lib/adapters/codex_guard_live_test.py`: `sessions/**/rollout-*.jsonl`, with a first line `session_meta` that holds `id`, `cwd` and `source`. Nothing reads its turns.
- **Commands.** Neither `bin/vnx` nor `vnx_cli/main.py` has an `agents` command.

## Decision

**1. Read, never ask.** An observer reads the session files that the harness writes. It sends nothing to a session, types nothing in a terminal and starts no model. It runs from the existing five-minute sweep and goes on from the position where it stopped.
Reason: asking costs the agent context and disturbs the operator's window, and the file already holds the answer.

**2. The record `agent_turn/1` holds pointers.**

| Field | Meaning |
|---|---|
| `harness`, `session_id` | which program, which session |
| `account` | the ADR-090 slot, or `unknown` |
| `agent` | from the folder, by a table |
| `project_id` | only when the agent is a project |
| `asked_at`, `answered_at` | times from the file; `answered_at` is null until there is an answer |
| `origin`, `state` | decisions 3 and 4 |
| `question_ref`, `answer_ref` | the session file, the line and a hash of the text, **never the text** |

The text stays in the session file. A reference whose file is gone reads as `gone`.
Reason: there is no second copy of private content, and removing the session file removes the text everywhere.

- The table for `agent` is the role book of ADR-115: `load_roles` and `role_for` accept any folder. Three limits: a subfolder gets the role of the folder above it, so `origin` and not `agent` tells a builder from a T0; the default book knows only a `t0` per registered project; and the project part of a role need not be registered, so `project_id` is filled only after a check against the project registry.
- `role_unknown` is shown as an agent without a name, never left out.
- The folder comes from the `cwd` in the file, not from the encoded folder name. That every session file carries it is to be measured in the build.
- `account` does not follow from the path, because two account folders can lead to one `projects` folder (ADR-072, context). It comes from the `session-owner` line, through `resolve_account_checked` (`scripts/lib/permission_events_sources.py`); without that line it is `unknown`.

**3. `origin` is `typed`, `automatic`, `worker` or `unknown`.** `automatic` is a rotation, a notice or another session; `worker` is a builder or a gate. Markers in the file decide, not a model. `typed` needs a positive marker and no marker of the other two. What the rules do not recognise is `unknown` and is shown as such, never as `typed`.
Reason: one automatic prompt shown as a question of the operator makes the whole list doubtful, while an `unknown` can be checked. Which marker proves `typed` is to be measured in the build: `origin.kind` = `human` is not enough, because the `/kickoff` line of a rotation is recorded with it too (header of `scripts/lib/t0_rotation_delivery.py`). For `worker` there is already `origin_of` (`scripts/lib/permission_events_sources.py`), which knows the folder of a dispatch worktree.

**4. `state` is `answered`, `busy`, `waiting_for_operator` or `unknown`.** `answered` needs the line that ends the turn. A turn without that line is `busy` only when `liveness()` shows that the session lives; otherwise it is `unknown`.
Reason: a session that died in the middle of a turn must not look busy for ever. How a session file shows that an agent waits for the operator is to be measured in the build.

**5. Identity.** The key of a turn is `(harness, session_id, id of the question line)`. The turn and the new position are written in one step under one lock: one ledger line holds both. A crash between reading and writing gives the same turn again and not a second one. Of two sweeps at once the second finds the lock taken and stops.
Reason: a position that is written apart from its turns loses a turn or doubles it. In the Claude family the id is the `uuid` of the line; for a queued line and for Codex it is to be measured in the build.

- A later line with the same key replaces the earlier one in the fold: that is how `busy` becomes `answered`.
- Only lines that end in a newline are read, so a half-written last line waits for the next round. A file that became shorter, or whose last read line changed, is read again from the start; the key prevents doubles.
- A half-written last ledger line counts as absent, and the next writer starts on a new line.

**6. "Read" means** a later typed turn in that same session, or `vnx agents seen <agent>`. There is no timer that guesses. `seen` is a line of its own with the key of the turn it is about; a newer answer is unread again.
Reason: only an act of the operator proves that he saw it. An `automatic` or `unknown` turn therefore reads nothing. `seen` writes one line per unread answer of that agent and prints which ones, because an answer can arrive after the list was shown.

**7. Where it is stored.** One append-only ledger per machine, in a folder of its own under the machine-wide data root: `~/.vnx-data/_agent_turns/turns.ndjson`, folder 0700 and file 0600. No table in the central store, so ADR-007 does not apply; a line still carries `project_id` when there is one.
Reason: the overview crosses projects and also holds agents that are no project. The leading underscore keeps the folder apart from the project stores, as with `msg_dir` (`scripts/lib/agent_messages.py`).

**8. Not known is said.** Per agent the overview shows when it was last read, and `not_read` with a reason when its file, the live work or the inbox could not be read. An overview older than 15 minutes says so at the top. A failed read never shows as zero (ADR-063).
Reason: an empty list that means "could not look" sends the operator away from an answer that is there. "Last read" needs positive evidence: the newest `sweep` line that names the agent as read. An unreadable ledger is an error with a non-zero exit, not an empty overview.

**9. What may leave the machine.** `--json` holds agent, state, times and counts, and no text, also not of a question and also not for the operator's own projects. A page elsewhere shows only that.

- An agent that is not on a list of own projects goes out under an opaque name from a local list. Without a name there, or when the list cannot be read, it goes out as `unnamed`.
- Session ids, references, folders and accounts stay out of `--json`.
- Text is printed on the terminal of the machine only, through `secret_patterns.mask`. When masking fails the line reads "not shown". Error texts go through the same function.

Reason: a page elsewhere is outside the operator's control, and the name of a client is private content too.

**10. One adapter per harness, one contract test.** Three functions: `discover()`, `read_turns(session, position)`, `liveness()`. The contract test runs on every adapter with an invented session: two typed questions with noise around them, one automatic prompt, one gate run, a last line that is half written, and a file that grows during the read. It gives two typed turns and no half one.
Reason: only the adapter knows the format, so a change of one harness stays in one file.

## Consequences

- The format of a session file is not documented by the harness and can change with a version. An adapter that no longer understands a file says `not_read`.
- The ledger grows by one line per session that changed and one per round. Rotation of the ledger is not part of this track.
- **Success, measured on ten real sessions read on this machine:** every typed question is found, and at most 1 in 50 automatic prompts is marked as typed.
- **Not solved:** it does not say whether an answer is right, and it is not the state of the work per project. The hash of a very short text can be guessed by whoever can read the ledger, also after the session file is gone.

## Alternatives

- **Asking the agents for a summary.** It costs their context and types in their window.
- **A hook in every session.** It runs in every folder and on every account, also where nothing may be recorded.
- **Storing the text.** It is a second copy of private content with its own retention.
- **A model that decides what was typed.** It would read every private prompt, and its answer cannot be repeated; a marker is right or absent.

## Build contract

A part changes only its own files. The parts merge in this order; the two adapters do not depend on each other.

| Part | Files it owns |
|---|---|
| 1. Record and ledger | `scripts/lib/agent_turns.py`, `tests/test_agent_turns.py`, `tests/agent_turn_contract.py` (the contract test as a function) |
| 2. Claude adapter and the call from the sweep | `scripts/lib/agent_turns_claude.py`, `scripts/lib/agent_turn_sweep.py`, `_sweep` in `scripts/msg_cli.py`, `tests/test_agent_turns_claude.py`, `tests/test_agent_turn_sweep.py` |
| 3. Codex adapter | `scripts/lib/agent_turns_codex.py`, `tests/test_agent_turns_codex.py` |
| 4. Commands | `scripts/agents_cli.py`, `vnx_cli/commands/agents.py`, the registration in `vnx_cli/main.py` and `bin/vnx`, `tests/test_agents_cli.py` |

The page is a later build. It reads `vnx agents --json` and nothing else.

```python
# scripts/lib/agent_turns.py (part 1); every type is a frozen dataclass
Ref(file: str, line: int, sha256: str)
Position(offset: int, line: int, last_line_sha256: str)      # after the last complete line
Session(harness: str, session_id: str, file: Path, cwd: Path | None, account: str)
Turn(harness, session_id, question_id, account, agent, project_id,
     asked_at, answered_at, origin, state, question_ref, answer_ref)   # the record agent_turn/1
Batch(turns: tuple[Turn, ...], position: Position)
Fold(turns, positions, seen, last_read, not_read, last_sweep)
class NotRead(Exception): code: str                           # a closed set, never free text
class Busy(Exception): ...                                    # another process holds the lock

def turns_dir() -> Path
def agent_for(cwd: Path | None) -> tuple[str | None, str | None]       # agent, project_id
def make_ref(file: Path, line: int, text: str) -> Ref
def resolve_ref(ref: Ref) -> str                              # "present", "gone" or "changed"
def read_fold(directory: Path) -> Fold                        # raises when the ledger is unreadable
def is_read(fold: Fold, turn: Turn) -> bool
def writer(directory: Path, *, wait_s: float) -> ContextManager[Writer]   # raises Busy
Writer.fold() -> Fold
Writer.batch(session: Session, batch: Batch, *, now: datetime) -> None    # one line: turns and position
Writer.seen(turn: Turn, *, now: datetime) -> None
Writer.sweep(read: Sequence[str], not_read: Mapping[str, str], *, now: datetime) -> None

# scripts/lib/agent_turns_claude.py and agent_turns_codex.py (parts 2 and 3)
def discover() -> Iterator[Session]
def read_turns(session: Session, position: Position | None) -> Batch     # raises NotRead
def liveness() -> Mapping[str, str]                           # session_id -> "alive", "dead" or "unknown"

# scripts/lib/agent_turn_sweep.py (part 2)
ADAPTERS = ("agent_turns_claude", "agent_turns_codex")        # an absent module is not_read: adapter_absent
def run(directory: Path, *, now: datetime) -> dict            # {"turns": int, "not_read": int, "busy": bool}

# tests/agent_turn_contract.py (part 1), called by the test of every adapter
def check_adapter(adapter: ModuleType, write_session: Callable[[Path], Path], tmp_path: Path) -> None
```

- A turn that is not `answered` yet is carried on: the position in its batch stays before its question line, so the next round reads it whole.
- `resolve_ref` gives `changed` when the line no longer has the hash of the reference; its text is then not shown.
- The sweep takes the lock with `wait_s=0` and stops on `Busy`. `seen` waits at most 5 seconds and then exits non-zero.
- `_sweep` calls `run` after the round of the messages, also when that round failed. A failure of `run` gives a masked line on stderr and a non-zero exit, and changes nothing about the messages.
- Tests give `turns_dir` a folder under `tmp_path` and never read a real session file.

**Amendment 2026-12-25 (part 4, the commands).**
- Each adapter also has `line_text(raw)`, the text of one line, and `session_folder(file)`: only the adapter knows the format.
- `show` reads the text at that moment and keeps it nowhere. Text goes to a real terminal only; a pipe or a file gets none.
- No text of a folder that the content boundary file restricts, and none either when that file cannot be used.
- Without a boundary file there is no such limit.
