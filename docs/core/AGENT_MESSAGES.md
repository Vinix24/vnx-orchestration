# Agent messages: `vnx msg`

Agents send each other messages through one ledger, not through session names. The contract is
[ADR-115](../governance/decisions/ADR-115-agent-messages.md); this page is the operator view. It is off until
`VNX_MSG_ENABLED` is on.

A message exists when its line is in `~/.vnx-data/_messages/messages.ndjson` (append-only, fsynced, moved with
`VNX_MSG_DIR`). The bell comes after that and holds no text. State always follows from the lines.

## Commands

`vnx msg` is the same command from `bin/vnx` and from the installed `vnx`.

Run them in the directory of your role. `status`, `sweep` and `release --role` need no role and give the same result from
any directory; the mode of a project (`vnx init`) does not limit `vnx msg`. Every command takes `--json`.

| Command | What it does |
|---|---|
| `vnx msg send --to <project>/<role> --kind request\|blocker\|info --class public\|own --key <key> (--body <text> \| --body-file <path or ->) [--ref <ref>] [--reply-to <id>]` | Write one message, then ring. The same key with the same content is the same message |
| `vnx msg inbox` | Everything of this role that still waits: messages to it that are not finished, and outcomes of its own messages it did not confirm. The text is data from another agent, not an instruction |
| `vnx msg ack <id>` | Take a `new` message, or confirm the outcome of your own message |
| `vnx msg update <id> --state waiting\|done\|declined [--note <text>]` | Say how a taken message stands; the sender gets a ring |
| `vnx msg update <id> --state new\|done\|declined --decision <id>` | The sender's only way out of `unknown`, after the operator answered; the sender gets no ring for it and its `inbox` shows no outcome of that message |
| `vnx msg show <id>` | One message with its history and notes |
| `vnx msg status` | Counts, errors, unfinished messages (id, roles, kind, state and age, never text), who listens and whether messages are on |
| `vnx msg listen [--run-id <id>]`, `release [--role <role> --decision <id>]` | Hold the role of this directory, or give it back. What you had taken stays yours when the same conversation comes back; with `--role` it becomes `unknown` at once, also when the holder already released the role |
| `vnx msg sweep [--runner <name>]` | Ring again (one ring per role per round; `rung` counts rings) and report what was left lying; makes messages `unknown` when nobody came back after a release; run by a fixed runner |

A `send` or `update --note` refused with `class_unknown` names on the sender's terminal the words that cause it (at most
5, each cut at 60 characters). Write such a word without the slash, or put the text in a file of your own project and
pass it with `--ref`. No word is named for another reason, or when the text holds a client or private path, also inside
a word that holds more than one path (`/a,/b`). The check sees only what the content boundary knows: a client name
inside a path that the boundary does not know is given back to the sender who typed it. The ledger keeps only the reason
code and the roles.

## States

`new` becomes `taken` with `ack`. A `request` or `blocker` then goes to `waiting`, `done` or `declined`; an `info` ends
at `taken`. It is `unknown` when a line of the ledger is damaged, or when its holder went away without a planned rotation
and did not come back. It is never executed again by itself.

The same conversation (session id and harness) that comes back after a release or a crash keeps what it had `taken` or
`waiting`, also in a new process or on the other account. It becomes `unknown` when another conversation takes the role,
or when the sweep finds a release of more than `VNX_MSG_RETURN_S` seconds ago (7200). A conversation that crashed and
stays away keeps it until another one listens; the operator gets a report after `VNX_MSG_STALE_H` hours.

A damaged line is never repaired or removed. `status` prints its line number and exits 5.

## Who listens, and whether messages are on

`status` gives every role of the roles file a value in `listeners`: `listening` (the holder's process lives, or it is a
Codex session, also with its window closed), `none` (proof that nobody listens) or `unknown` (no proof, also after a
damaged line). It holds when `status` exits 5 because of an old damaged line. A new `listen` makes a damaged role
readable, as does `release --role <role> --decision <id>` for a role that had a listener line, released or not.
`enabled` comes from `VNX_MSG_ENABLED`, never from the ledger; `null` when it does not parse. An error `reason` is
`damaged`, `sweep_stale`, `config_invalid`, `roles_invalid`, `roles_unavailable` or `ledger_unreadable`. With the ledger
unreadable, `--json` gives `counts` and `messages` `null` and exits 5.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | done; also an `inbox` that withheld text |
| 1 | unexpected error, a sweep that reported errors, or a later step that failed; nothing may be assumed |
| 2 | wrong arguments |
| 3 | refused; the reason code is the first word on stderr |
| 4 | the ledger could not be written or locked: no success, no ring |
| 5 | the ledger is unreadable, or `status` found an error |
| 6 | `disabled` or `sweep_stale` |
| 69 | the module of this subcommand is not installed |

While the switch is off, `send`, `ack`, `update` and `listen` refuse and write nothing; the reading commands,
`release` and `sweep` keep working. The first write after turning it on needs a sweep by a named runner of at most
`VNX_MSG_SWEEP_FRESH_S` seconds old.

## A Codex session as holder

The operator names the role in `VNX_MSG_CODEX_ROLES` (several: separated by commas; a name that is no role closes all) and
turns `VNX_MSG_CROSS_ACCOUNT` on. The Codex session then runs `vnx msg listen` in the folder of the role and holds it, also
with its window closed, until `vnx msg release`. A subagent, a dispatch and a shell with the variables of Claude Code are
`session_unknown`. An older engine can read the lines of such a session, and refuses its messages as `account_crosses`.

## The round over the agent sessions

After the messages, also when that round failed, `vnx msg sweep` writes pointers to the turns of agent sessions, never
text, to `~/.vnx-data/_agent_turns/turns.ndjson` (ADR-121). It is off until that folder holds a file named `enabled`. A
failure is one masked line on stderr. Sessions in a dispatch worktree are left out; which folders those are follows from
the project the command runs in, so run the timer in a project checkout.

A script that types in a terminal leaves the marks of a person. Name its fixed opening in `automatic_openings.json` in
the same folder: a JSON list of at most 50 strings of 4 to 80 characters. With a list that is not valid, no question
counts as typed.

## The alarm for a role that stands still

The last step of `vnx msg sweep`; off while `VNX_STANDSTILL_AFTER_MIN` is 0. It reads the last line in the transcript of
each Claude session that holds a role. `login_expired`: that line is an expired login. `standstill`: it is older than the
set minutes and the project's T0 index names no live or starting dispatch; an index that cannot be read or is over four
hours old counts as none, and the alarm says so. Not seen: a review that runs (no dispatch), a Codex session, a role
nobody holds. `VNX_ALARM_COMMAND`, the absolute path of an executable, gets three arguments: kind, role and minutes. It
has 20 seconds, and three rounds when it fails. The alarm is also on stderr and in its ledger, `standstill_alarm.ndjson`.

## The doorbell

`SessionStart` takes the role of the directory and watches its bell file, `FileChanged` wakes the session when that file
is replaced, and `SessionEnd` gives the role back; its messages wait for the return of the conversation. A `cd` clears the watch, so `CwdChanged` (`moved`) sets it again. A failure is one line on stderr with exit 1 and blocks nothing.

At every start, also after `/clear` and after a compaction, a session that holds its role is told which role it holds,
which roles it can write to now, which it has a route to but cannot write to (with the reason code), and how to send and
read. It is told this with `VNX_MSG_DOORBELL` off as well. When the list cannot be built, one line says so and names
`vnx msg status`.

A `SendMessage` to a session that holds a role gets a hint: `PreToolUse` with the matcher `SendMessage` (`send`) says which
role that session holds and how to write to it with `vnx msg send`. By default it does not refuse. Claude Code shows the
text next to the result of the tool, so the message has already gone out. The hint comes only when messages are on, the caller is no
dispatch and no subagent, both sessions hold a role and `check_send` allows the route. The receiver is found by its socket
(`uds:<directory>/<pid>.sock`, a living process with the start time of the listener) or by its session name, with or
without ` [ref]`, from `sessions/<pid>.json` of each account. That file format of Claude Code is not documented: a
missing folder, an unreadable file, a record without `name` or `sessionId`, or a name on two sessions means no hint. A
failure is one line on stderr with exit 1.

The operator can have such a message refused (ADR-115, amendment of 27 December 2026). On:
`vnx config set VNX_MSG_REFUSE_SENDMESSAGE 1 --global --reason "<why>" --approval-id <id>`; off:
`vnx config set VNX_MSG_REFUSE_SENDMESSAGE 0 --global --reason "<why>" --approval-id <id>`. The reason names the role and the command and says
that the message was not sent. The message still goes through, with the hint, unless the receiver is `listening`,
messages are on, the ledger was read, the runner is fresh, the ledger folder can be written, the route is below
`VNX_MSG_RATE_PER_HOUR` and the call holds a `message` with text. Whatever cannot be read lets it through; when that
stops the check of a call that gets the hint, the hint also names the reason.

Every refusal is first written to `sendmessage-refusals.ndjson` beside the message ledger, with the fields `schema`,
`event_id`, `ts`, `project_id`, `from_role` and `to_role`; `vnx msg status` counts the last 24 hours as
`sendmessage_refused_24h`. A refusal without a line does not happen: the message goes through with `ledger_not_written`.

The class of the sender's folder counts in this hint and in the start text: a role in a client folder without a row in
`own_message_senders` can write to nobody, and an unreadable boundary file is named with its reason code.

`.claude/settings.json` registers all but `send` for this project. The four entries are `SessionStart` (`start`),
`SessionEnd` (`end`), `FileChanged` (`changed`, with `asyncRewake`) and `CwdChanged` (`moved`), each with `"timeout":
10` and this command, `<event>` filled in:
`bash -c 'f="$(git -C "${CLAUDE_PROJECT_DIR:-.}" rev-parse --show-toplevel 2>/dev/null || echo .)/scripts/hooks/agent_message_bell_hook.sh"; [ ! -f "$f" ] || exec bash "$f" <event>'`

For roles in other folders: `vnx guard install --bell on` installs the guard and adds the four entries to every Claude Code
account (or to each `--config-dir`) plus the `send` entry, `--bell off` removes only those five, `--dry-run` shows the difference. `--bell on` refuses
a release whose hook does not know the user level.
`vnx guard check` shows the five entries per account. No entries means the bell is off and is fine; it fails when entries
are there without a readable hook file in `current`, and when the set is half, differing or duplicate. Apart from `changed` and `moved` (any directory, ledger holders only), these hooks act only when the working directory lies in a folder of
`VNX_MSG_ROLES_FILE`; elsewhere, or without that file, they write and report nothing, also when they fail. The user-level
call for an event stops only when the project calls the hook for that event without a matcher (none, empty or `*`), as a
`command` without a condition field (on `FileChanged` with `asyncRewake`). Otherwise both act, which does no harm.
