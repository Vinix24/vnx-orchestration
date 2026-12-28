"""Run ``scripts/daily_metrics.py`` in a subprocess with its directories pinned.

The sources and commands directories are module constants, not environment
knobs, so a subprocess test sets them on the loaded modules before ``main``.
The CI reader talks to GitHub, so it is a stand-in that returns ``ci``, and the
local-gate writer returns ``local``; both succeed unless a test says otherwise.
``{"raise": text}`` makes a writer raise inside the real reader.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
CLI = REPO_ROOT / "scripts" / "daily_metrics.py"

_BOOT = """
import importlib.util, json, sys
from pathlib import Path

cli, sources, commands, readers = sys.argv[1:5]
sys.argv = [cli, *sys.argv[5:]]
spec = importlib.util.spec_from_file_location("daily_metrics_cli", cli)
module = importlib.util.module_from_spec(spec)
sys.modules["daily_metrics_cli"] = module
spec.loader.exec_module(module)
from daily_metrics import collect
from daily_metrics.sources import ci_runs, local_gate_runs

def stand_in(source, writer, result):
    def write(*args, **kwargs):
        if "raise" in result:
            raise RuntimeError(result["raise"])
        return dict(result)

    setattr(source, writer, write)

ci, local = json.loads(readers)
stand_in(ci_runs, "write_runs", ci)
stand_in(local_gate_runs, "write_local_runs", local)
# The real CI reader needs a registered project before it reaches its writer.
if "raise" not in ci:
    collect.collect_ci_runs = lambda *args, **kwargs: dict(ci)
real_local = collect.collect_local_gate_runs
collect.collect_local_gate_runs = lambda project_id, now, state_dir, **kwargs: real_local(
    project_id, now, state_dir, project_root=Path(state_dir).parent, **kwargs)
collect.SOURCES_DIR = Path(sources)
if commands:
    module.COMMANDS_DIR = Path(commands)
raise SystemExit(module.main(sys.argv[1:]))
"""


READ_OK = {"reason": None, "skipped_attempts": []}


def cli_command(sources_dir: Path, args: list[str], commands_dir: Path | None = None,
                ci: dict = READ_OK, local: dict = READ_OK) -> list[str]:
    """The argv that runs the CLI with ``sources_dir`` and ``commands_dir`` pinned."""
    return [sys.executable, "-c", _BOOT, str(CLI), str(sources_dir),
            str(commands_dir) if commands_dir else "", json.dumps([ci, local]), *args]
