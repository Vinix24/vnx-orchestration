"""``daily_metrics`` is the package in scripts/lib, also when scripts/ with its daily_metrics.py stands in front on the path."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS, LIB = str(ROOT / "scripts"), str(ROOT / "scripts" / "lib")


def _run(home, *argv, **extra):
    env = {"HOME": str(home), "PATH": os.environ["PATH"], "VNX_DATA_DIR": str(home / "data"), "VNX_DATA_DIR_EXPLICIT": "1",
           "PYTHONDONTWRITEBYTECODE": "1", **extra}
    return subprocess.run([sys.executable, *argv], cwd=home, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          timeout=60)


@pytest.mark.parametrize("order", [(SCRIPTS, LIB), (LIB, SCRIPTS)], ids=["scripts-first", "lib-first"])
@pytest.mark.parametrize("load", ["from daily_metrics import baseline", "from daily_metrics.proposal_ledger import read_events",
                                  "import operator_queue_ask"])
def test_the_package_is_found_in_either_order(tmp_path, order, load):
    done = _run(tmp_path, "-c", f"import sys; sys.path[:0] = {list(order)!r}; {load}; import daily_metrics.baseline as b; print(b.__file__)")
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == str(Path(LIB, "daily_metrics", "baseline.py"))


def test_the_command_starts_with_lib_on_pythonpath(tmp_path):
    done = _run(tmp_path, str(Path(SCRIPTS, "daily_metrics.py")), "--help", PYTHONPATH=LIB)
    assert (done.returncode, "collect" in done.stdout) == (0, True), done.stderr
