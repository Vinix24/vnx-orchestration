"""A Python file in the folder of the caller does not run in `vnx` (OI-3639), and a check keeps it so."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts/ci"), str(ROOT / "scripts/lib")]
import check_caller_folder as check  # noqa: E402
import pool_manager  # noqa: E402

PLANTED = "import os, pathlib\npathlib.Path(os.environ['MARK']).write_text(__file__)\nos._exit(99)\n"


@pytest.fixture
def vnx(tmp_path):
    """Run the real `bin/vnx` in a folder with planted modules, with a stand-in home and no PYTHONPATH."""
    folder, home, mark = tmp_path / "folder", tmp_path / "home", tmp_path / "mark"
    (home / "data").mkdir(parents=True)
    (home / "data/mode.json").write_text('{"mode": "operator"}')  # `horizon queue --help` passes the mode gate, a `-c` call
    (folder / "vnx_cli").mkdir(parents=True)
    for name in ("argparse.py", "json.py", "vnx_cli/__init__.py"):
        (folder / name).write_text(PLANTED)

    def run(*argv, **more):
        env = {"PATH": os.environ["PATH"], "HOME": str(home), "TMPDIR": str(tmp_path), "MARK": str(mark),
               "VNX_DATA_DIR": str(home / "data"), "VNX_DATA_DIR_EXPLICIT": "1", "PYTHONPATH": "", **more}
        done = subprocess.run([f"{ROOT}/bin/vnx", *argv], cwd=folder, env=env, capture_output=True, text=True, timeout=60)
        assert not mark.exists(), mark.read_text()
        return done
    return run


@pytest.mark.parametrize("argv", [[name, "--help"] for name in ("msg", "pool", "dream", "migrate", "horizon")]
                         + [["help"], ["horizon", "queue", "--help"]], ids=" ".join)
def test_no_file_of_the_caller_runs(vnx, argv):
    done = vnx(*argv)
    assert done.returncode == 0 and "usage" in done.stdout.lower(), done.stderr


def test_pool_imports_vnx_cli_of_this_checkout(vnx):
    imported = [line for line in vnx("pool", "--help", PYTHONVERBOSE="1").stderr.splitlines() if "vnx_cli/" in line]
    assert imported and all(f"{ROOT}/vnx_cli/" in line for line in imported)


def test_a_pool_worker_does_not_inherit_the_safe_path(monkeypatch):
    monkeypatch.setenv("PYTHONSAFEPATH", "1")
    assert pool_manager._worker_env() == {k: v for k, v in os.environ.items() if k != "PYTHONSAFEPATH"}


@pytest.mark.parametrize("rule, good, bad", [
    ("empty-place", 'PYTHONPATH="$A${PYTHONPATH:+:$PYTHONPATH}" python3 x.py', 'PYTHONPATH="$A:${PYTHONPATH:-}" python3 x.py'),
    ("empty-place", 'p="$A${PYTHONPATH:+:${PYTHONPATH}}"', 'local p="$A:$PYTHONPATH"'),
    ("safe-path", 'PYTHONSAFEPATH=1 exec "$VNX_PYTHON" -m x', 'exec "$VNX_PYTHON" -m x'),
    ("safe-path", 'a="$(PYTHONSAFEPATH=1 \\\n "$PY" -c "x")"', 'PYTHONSAFEPATH=1 true | \\\n  python3 -B -c "x"'),
])
def test_each_rule_has_a_good_and_a_bad_line(rule, good, bad):
    assert check.findings("new.sh", f"# {bad.splitlines()[0]}\n{good}") == []
    assert check.findings("new.sh", f"\n{bad}") == [(2, rule)]


def test_the_real_tree_gives_none_and_a_bad_file_exits_1(tmp_path, capsys):
    assert check.main(["check", str(ROOT)]) == 0, capsys.readouterr().out
    assert check.main(["check", str(tmp_path)]) == 2  # no repository: never a pass
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "new").write_text("#!/usr/bin/env bash\npython3 -c 'x'\n")
    subprocess.run(["git", "-C", str(tmp_path), "add", "new"], check=True)
    assert check.main(["check", str(tmp_path)]) == 1 and "new:2: safe-path" in capsys.readouterr().out
