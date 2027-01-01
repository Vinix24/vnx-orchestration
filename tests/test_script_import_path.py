"""scripts/lib comes before scripts/, so the package daily_metrics is not shadowed by scripts/daily_metrics.py."""
import os
import re
import subprocess
import sys
import warnings
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS, LIB = ROOT / "scripts", ROOT / "scripts" / "lib"
# A script without argparse would run for real on --help, so it is only loaded.
CHILD = """import runpy, sys
script = sys.argv[1]; sys.path[0:1] = sys.argv[2:4]; sys.argv = [script, "--help"]
runpy.run_path(script, run_name="__main__" if "argparse" in open(script, encoding="utf-8").read() else "load")"""


def _env(home):
    return {"HOME": str(home), "PATH": f"{Path(sys.executable).parent}:{os.environ['PATH']}",
            "VNX_DATA_DIR": str(home / "data"), "VNX_DATA_DIR_EXPLICIT": "1", "PYTHONDONTWRITEBYTECODE": "1"}


def test_morning_round_agenda_from_a_checkout_answers_about_the_missing_snapshot(tmp_path):
    register = tmp_path / "projects.json"
    register.write_text('{"projects": [{"project_id": "proj-a", "data_dir": "d"}]}')
    done = subprocess.run(
        [str(ROOT / "bin" / "vnx"), "morning-round", "agenda", "--project-id", "proj-a",
         "--state-dir", str(tmp_path / "state"), "--registry", str(register)],
        cwd=tmp_path, env=_env(tmp_path), capture_output=True, text=True, timeout=60)
    assert done.returncode == 1 and "snapshot" in done.stderr and "ImportError" not in done.stderr, done.stderr


def test_every_script_that_bin_vnx_starts_can_be_imported(tmp_path):
    names = sorted(set(re.findall(r"\$VNX_HOME/scripts/(\w+\.py)", (ROOT / "bin" / "vnx").read_text("utf-8"))))
    assert "morning_round_cli.py" in names

    def load(name):
        return subprocess.run([sys.executable, "-c", CHILD, str(SCRIPTS / name), str(SCRIPTS), str(LIB)], cwd=tmp_path,
                              env=_env(tmp_path), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=25)

    with ThreadPoolExecutor(8) as pool:
        results, broken = dict(zip(names, pool.map(load, names))), {}
    for name, done in results.items():
        error = re.search(r"^(?:ImportError|ModuleNotFoundError): .*", done.stderr, re.MULTILINE)
        if not error or done.returncode == 0:
            continue
        missing = re.search(r"No module named '(\w+)", error.group())
        local = missing and any(list(folder.glob(f"{missing[1]}*")) for folder in (ROOT, SCRIPTS, LIB))
        if missing and not local:
            warnings.warn(f"{name}: package {missing[1]} is not installed")
        else:
            broken[name] = error.group()
    assert broken == {}


@pytest.mark.parametrize("name", ["backfill_receipt_id", "intelligence_backfill", "pr_merge", "producer_freshness_monitor",
                                  "reconcile_provenance", "rework_report"])
def test_the_package_is_found_after_a_script_is_loaded(tmp_path, name):
    """These scripts put both folders on the path; a later import of daily_metrics hit scripts/daily_metrics.py."""
    # Twice: the first load also imports modules that put lib in front themselves. run_path leaves sys.path as the
    # script made it when the script is a file; the assert says so, because the import after it depends on that.
    code = ("import runpy, sys\nfor _ in 'ab': runpy.run_path(sys.argv[1], run_name='load')\n"
            "assert sys.argv[2] in sys.path, 'run_path took the folder off the path'\nimport daily_metrics.proposal_ledger")
    done = subprocess.run([sys.executable, "-c", code, str(SCRIPTS / f"{name}.py"), str(LIB)], cwd=tmp_path, env=_env(tmp_path),
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
