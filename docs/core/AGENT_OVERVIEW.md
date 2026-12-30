# Overview of agents (`vnx agents`)

The reading side of the turns ledger of the five-minute sweep (ADR-121).

- `vnx agents`: one line per agent, those that wait for you first, with the last question (120 characters).
- `vnx agents show <agent> [--last N]`: the last N turns (default 3), read from the session file at that moment.
- `vnx agents seen <agent>`: marks every unread answer of that agent as read and prints which ones.
- `vnx agents --json`: agent, state, times and counts for a page elsewhere, without any text.

Only questions that you typed, or whose origin is unknown (marked), are shown and counted. The states:

- `waiting_for_operator`: the agent asks you something. `busy`: the turn runs and the session lives.
- `answered`: the turn ended; `unread` counts the answers you have not read.
- `unknown`: it cannot be told, for instance because the session died in the middle of a turn.

An answer is read when you type a later question in that session, or run `seen`. A newer answer is unread again.
At first use, each session's last answer of the past 14 days is unread; `vnx agents seen <agent>` clears it once per agent.

The list says when the newest sweep is older than 15 minutes, never ran, or is off. What could not be
read has a code (`not_read`, `live_work_*`, `inbox_*`) and is never shown as zero.
## Names in `--json`
`~/.vnx/agent_names.json` says under which name an agent goes out. An invented example:
```json
{"version": 1, "own": ["garden/t0"], "opaque": {"harbor/t0": "lantern"}}
```

An agent in `own` keeps its name, one in `opaque` gets the name there, every other one is `unnamed`. An opaque name
has the form `[a-z0-9][a-z0-9-]{0,30}`, is used once and is not (a part of) the name of an agent. When the file is
absent or breaks a rule, every agent is `unnamed` and `names` says `absent` or `invalid`.
`--json` leaves out all text, session ids, references, folders, accounts and hashes.
## When no text is shown
- Output that is not a terminal (a pipe, a file, the shell of an agent): `show` refuses.
- A session of the agent runs in a `client` or `personal` folder of `~/.vnx/content_boundary.json`, its folder is
  not known, a project marker cannot be read, or that file is there and cannot be used.
- **Without a boundary file nothing is restricted.** Put this in it, with your own folders:
```json
{"version": 1, "client_roots": ["~/work/clients"], "personal_roots": ["~/private"], "client_project_ids": []}
```
A line that no longer matches reads `changed`, a removed session file `gone` (not restricted). Secrets are masked.
