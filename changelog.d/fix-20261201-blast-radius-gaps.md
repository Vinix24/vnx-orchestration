- Blast radius: `vnx deliverable fireable` reads a deliverable's metadata `dispatch_paths` when no spec is
  staged, and a bare `tests`, `docs` or `changelog.d` no longer counts as a file (so it never overlaps).
