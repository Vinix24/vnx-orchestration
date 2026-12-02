- T0 auto-compact window (#3256): the T0 launches (`t0_rotate_spawn.sh`, `start.sh`) pass `--settings` with
  `autoCompactWindow` = HARD band + 100000, because Claude Code auto-compacts at 400k, below the FORCE and HARD bands, so a
  compacted T0 measured a small context and never rotated. The context guard also treats a session with an automatic
  compact boundary and no latch as FORCE.
