"""S3b: the lane collects .vnx/report/<id>.md and .junit.xml from the worktree (ADR-100)."""
from __future__ import annotations

import os
import subprocess
import sys
import types
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))

import dispatch_envelope as de
import lane_publication as lp

DID = "dlv-test0001"


@pytest.fixture
def d(tmp_path):
    wt, data = tmp_path / "wt", tmp_path / "data"
    (wt / ".vnx" / "report").mkdir(parents=True)
    data.mkdir()
    return {"wt": wt, "rep": wt / ".vnx" / "report", "data": data, "out": data / "unified_reports", "tmp": tmp_path}


def collect(d):
    return lp.collect_report(dispatch_id=DID, wt_path=d["wt"], data_dir=d["data"])


def test_report_and_junit_arrive_under_lane_id(d):
    (d["rep"] / f"{DID}.md").write_text("# report")
    (d["rep"] / f"{DID}.junit.xml").write_text("<testsuite/>")
    assert sorted(collect(d)) == [f"{DID}.junit.xml", f"{DID}.md"]
    assert (d["out"] / f"{DID}.md").read_text() == "# report"
    assert (d["out"] / f"{DID}.junit.xml").read_text() == "<testsuite/>"
    assert [p.name for p in d["out"].iterdir() if p.name.startswith(".")] == []  # no temp left


def test_symlinked_report_refused(d):
    secret = d["tmp"] / "secret.md"
    secret.write_text("secret")
    (d["rep"] / f"{DID}.md").symlink_to(secret)
    assert collect(d) == []
    assert not d["out"].exists() or list(d["out"].iterdir()) == []


def test_directory_with_report_name_refused(d):
    (d["rep"] / f"{DID}.md").mkdir()
    assert collect(d) == []
    assert not d["out"].exists() or list(d["out"].iterdir()) == []


def test_other_dispatch_name_not_copied(d):
    (d["rep"] / "dlv-other999.md").write_text("not mine")
    assert collect(d) == []
    assert not d["out"].exists() or list(d["out"].iterdir()) == []


@pytest.mark.parametrize("bad", ["../x", "/abs", "a/b", "", ".hidden", None])
def test_invalid_dispatch_id_refused(d, bad):
    assert lp.collect_report(dispatch_id=bad, wt_path=d["wt"], data_dir=d["data"]) == []


def test_oversized_report_refused(d):
    (d["rep"] / f"{DID}.md").write_bytes(b"x" * (lp.REPORT_MAX_BYTES + 1))
    assert collect(d) == []


def test_parent_symlink_refused(d):
    outside = d["tmp"] / "outside"
    outside.mkdir()
    (outside / f"{DID}.md").write_text("outside")
    d["rep"].rmdir()
    d["rep"].symlink_to(outside)
    assert collect(d) == []
    vnx = d["wt"] / ".vnx"
    vnx_real = d["tmp"] / "vnx_real"
    d["rep"].unlink()
    vnx.rename(vnx_real)
    vnx.symlink_to(d["tmp"] / "outside_vnx")
    (d["tmp"] / "outside_vnx" / "report").mkdir(parents=True)
    (d["tmp"] / "outside_vnx" / "report" / f"{DID}.md").write_text("outside")
    assert collect(d) == []
    assert not d["out"].exists() or list(d["out"].iterdir()) == []


def test_swap_after_walk_started_never_reads_outside(d):
    """The walk holds descriptors: swapping a parent for a symlink mid-walk changes nothing."""
    (d["rep"] / f"{DID}.md").write_text("mine")
    outside = d["tmp"] / "outside"
    (outside / "report").mkdir(parents=True)
    (outside / "report" / f"{DID}.md").write_text("outside")
    real_open, swapped = os.open, []

    def swapping_open(path, flags, *a, **k):
        if path == "report" and not swapped:  # .vnx fd is held; now swap the path name
            swapped.append(1)
            os.rename(d["wt"] / ".vnx", d["tmp"] / "moved")
            os.symlink(outside, d["wt"] / ".vnx")
        return real_open(path, flags, *a, **k)

    with patch("lane_publication.os.open", side_effect=swapping_open):
        collect(d)
    assert swapped
    assert (d["out"] / f"{DID}.md").read_text() == "mine"


FIFO_CHILD = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import lane_publication as lp
print(lp.collect_report(dispatch_id=sys.argv[2], wt_path=Path(sys.argv[3]), data_dir=Path(sys.argv[4])))
"""


def test_fifo_does_not_hang_the_lane(d):
    os.mkfifo(d["rep"] / f"{DID}.md")
    lib = str(Path(__file__).resolve().parent.parent / "scripts" / "lib")
    proc = subprocess.run([sys.executable, "-c", FIFO_CHILD, lib, DID, str(d["wt"]), str(d["data"])],
                          capture_output=True, text=True, timeout=5)
    assert proc.returncode == 0 and proc.stdout.strip() == "[]"
    assert not d["out"].exists() or list(d["out"].iterdir()) == []


def test_other_dispatch_report_never_overwritten(d):
    d["out"].mkdir()
    (d["out"] / f"{DID}.md").write_text("existing")
    (d["rep"] / f"{DID}.md").write_text("from worktree")
    assert collect(d) == []
    assert (d["out"] / f"{DID}.md").read_text() == "existing"
    other = d["out"] / "dlv-other999.md"
    other.write_text("other")
    collect(d)
    assert other.read_text() == "other"


def test_existing_report_of_this_dispatch_kept_junit_still_collected(d):
    d["out"].mkdir()
    (d["out"] / f"{DID}.md").write_text("worker wrote this straight to the store")
    (d["rep"] / f"{DID}.md").write_text("worktree copy")
    (d["rep"] / f"{DID}.junit.xml").write_text("<j/>")
    assert collect(d) == [f"{DID}.junit.xml"]
    assert (d["out"] / f"{DID}.md").read_text() == "worker wrote this straight to the store"


def test_no_report_anywhere_collects_nothing(d):
    assert collect(d) == []
    assert not d["out"].exists() or list(d["out"].iterdir()) == []  # report_missing stays the gate's call


def test_lane_publish_collects_in_every_state_and_survives_errors(d):
    (d["rep"] / f"{DID}.md").write_text("r")
    res = types.SimpleNamespace()
    out, state = de._lane_publish("clean", DID, d["wt"], d["tmp"], "dispatch/x", None, res, data_dir=d["data"])
    assert (out, state) == (res, "clean")
    assert (d["out"] / f"{DID}.md").read_text() == "r"
    with patch("lane_publication.collect_report", side_effect=RuntimeError("boom")):
        assert de._lane_publish("clean", DID, d["wt"], d["tmp"], "x", None, res, data_dir=d["data"]) == (res, "clean")
    # no data_dir: nothing collected, behaviour unchanged
    (d["out"] / f"{DID}.md").unlink()
    de._lane_publish("clean", DID, d["wt"], d["tmp"], "x", None, res)
    assert not (d["out"] / f"{DID}.md").exists()
