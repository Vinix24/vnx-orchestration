# What `vnx handoff show` reads

> Rotation of a T0 is described in one place: `docs/operations/T0_CONTEXT_ROTATION.md`.

`vnx handoff show` prints the briefing of a `handoff.md` that a person points it at. No part of
a rotation calls it.

```
vnx handoff show [--logdir DIR] [--terminal T0] [--project-id ID] [--project-dir DIR]
```

- With `--logdir` it reads the `handoff.md` in `DIR` and needs no project.
- Without it, it looks in `rotation_handovers/<terminal>/` under the data root of the project
  (`scripts/lib/context_rotation.py`). Nothing writes a handoff there any more. When there is
  none, the message names `daily-log/handoff.md` in the project and `--logdir`.
- `--terminal` must be a bare name: letters, digits, `_` and `-`.
- Exit codes: 0 with a briefing, 1 when there is no `handoff.md`, 2 on a usage error or a
  project id that does not resolve.

`scripts/lib/handoff_reader.py` reads four frontmatter fields and three sections. A field or
section that is absent does not stop it: a field prints empty and a section prints
`(none recorded)`.

```markdown
---
context: t0-rotation
project: <project_id>
date: <ISO-8601 UTC>
branch: <git branch>
---

## Waar we middenin zitten

## State

## Next steps
```

---

## The audit trail: `context_rotation_continuation`

The worker rotation system (`hooks/vnx_rotate.sh`) emits the
`context_rotation_continuation` event on every rotation it performs;
`scripts/lib/conversation_read_model.py` chains those events by
`dispatch_id`. `vnx handoff show` writes no receipt.
