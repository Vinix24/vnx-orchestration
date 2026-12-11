- Builder sandbox (S9k): the `refuse` case of `scripts/probes/builder_round2_probe.py` now reaches the lane:
  it stages with one `dispatch_paths` entry, reports a refusal at the door as a failed `door` line, and
  removes its own `pending/` spec.
