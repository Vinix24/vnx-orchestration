- Daemons (tmux-laag-opruimen C9): `scripts/vnx_supervisor_simple.sh` and `scripts/notify_dispatch.py` are removed. The
  daemon register lists what a launchd `KeepAlive` job runs; the intelligence daemon is parked.
  - `vnx stop` stops only what `vnx start` and `vnx resume` start: the receipt processor and its restart wrapper. It
    now also stops a wrapper that `vnx resume` started, and leaves the one launchd runs. A one-shot job such as the
    learning loop keeps running.
  - Before you upgrade, run `vnx stop` on the old release: a supervisor still running from an older release is not stopped
    by `vnx stop` after the upgrade.
  - `dashboard_status.json` no longer has `metrics`, `processes.supervisor` and `processes.ack_dispatcher`. `vnx restart`
    no longer knows `vnx_supervisor` and `intelligence_daemon`.
