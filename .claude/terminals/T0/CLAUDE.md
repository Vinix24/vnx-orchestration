<!--
  Thin T0 pointer. The canonical orchestrator role lives in role-orchestrator.md
  and is identical across the whole fleet — synced by `vnx role sync`.

  DO NOT edit role-orchestrator.md inside a consumer project: edit it in the VNX
  keystone (github.com/Vinix24/vnx-orchestration) and run `vnx role sync` to
  propagate. Project-specific context goes BELOW the import, in its own section,
  and is the only sanctioned per-project deviation.
-->

@role-orchestrator.md

<!--
  The t0-orchestrator SKILL.md is NOT `@`-imported here: an import of a file outside this
  directory tree blocks session start on an interactive trust prompt, and an autonomous T0
  spawn hangs on it. The SessionStart hook (`hooks/sessionstart.sh`) injects it instead.
-->
