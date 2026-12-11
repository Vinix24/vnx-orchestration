- Data-dir guard (config-een-oppervlak PR-Q3c-2): `VNX_DATA_DIR_GUARD` is gone. The guard follows
  `VNX_ENFORCEMENT_PROFILE`: `shadow` warns, `enforced` aborts in `config_runtime.autowire` after the
  config store is read. Path resolution only warns and records; it never aborts.
  - `off` no longer exists: a mismatching data dir always warns. A leftover `VNX_DATA_DIR_GUARD` is ignored.
