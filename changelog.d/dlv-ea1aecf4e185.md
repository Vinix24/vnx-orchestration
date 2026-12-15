- Git-target guard (config-een-oppervlak PR-Q4): the `VNX_GIT_TARGET_GUARD` env valve is removed, together
  with `git_target_guard.guard_enabled()`. The guard is armed exactly when a dispatch id is set and the git
  target resolves to the main checkout; no env name switches it off. The test suite no longer defaults the
  valve to `0`: `tests/conftest.py` removes `VNX_CURRENT_DISPATCH_ID` and `VNX_DISPATCH_ID` at import, so
  neither the pytest process nor any child it spawns is a dispatch.
