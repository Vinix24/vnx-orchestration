"""O1b (opruimronde-voor-2-0, dispatch dlv-67c83d4cb2dd): the dashboard web
server on :4173 is gone, and nothing outside history still names it."""

from __future__ import annotations

import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
# Assembled from parts so this file never matches its own pattern.
_DIR = "dashboard"
PATTERN = "|".join((
    "serve_" + _DIR,
    _DIR + "/api_",
    "launch-" + _DIR,
    _DIR + r"/index\.html",
))
HISTORY = (
    ":!CHANGELOG.md",
    ":!docs/governance/decisions",
    ":!docs/_archive",
    ":!docs/investigations",
    ":!claudedocs",
    ":!scripts/ci/retired_paths.d",
)


def test_dashboard_directory_is_absent():
    assert not (REPO / "dashboard").exists()


def test_nothing_tracked_under_dashboard():
    out = subprocess.run(
        ["git", "ls-files", "--", "dashboard"],
        cwd=REPO, capture_output=True, text=True, check=True,
    )
    assert out.stdout.strip() == ""


def test_no_reference_to_the_server_outside_history():
    proc = subprocess.run(
        ["git", "grep", "-nE", PATTERN, "--", ".", *HISTORY],
        cwd=REPO, capture_output=True, text=True,
    )
    # git grep: 1 = no match, 0 = matches, anything else = the grep itself failed.
    assert proc.returncode in (0, 1), f"git grep failed: {proc.stderr}"
    assert proc.returncode == 1, f"still referenced:\n{proc.stdout}"
