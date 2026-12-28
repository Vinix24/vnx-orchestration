"""builder_warnings: the store, its place in live work and the printed lines (ADR-112 decision 7)."""
import sys
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest

_ROOT = Path(__file__).resolve().parents[1]
for _p in (_ROOT / "scripts", _ROOT / "scripts" / "lib", _ROOT / "scripts" / "cli"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import build_project_status as bps  # noqa: E402
import build_t0_state as bts  # noqa: E402
import builder_warnings as bw  # noqa: E402
import vnx_status as vs  # noqa: E402
from append_receipt_internals.lifecycle import AppendReceiptError  # noqa: E402
from builder_liveness import shown_command  # noqa: E402

AT = datetime(2026, 12, 28, 10, 0, tzinfo=timezone.utc)


def warn(state, dispatch="fix-a", project="alpha", attempt=1, kind="wait", number=1, at=AT, **more):
    values = dict(state="waiting", silence_seconds=3900, age_seconds=4200, waits_on="pytest")
    values.update(more)
    return bw.write_warning(state, project, dispatch, attempt, kind=kind, number=number, warned_at=at, **values)


def read(state, dispatch="fix-a", project="alpha", **more):
    return bw.read_warnings(state, project, dispatch, **more)


def test_same_kind_updates_and_three_kinds_give_three(tmp_path):
    warn(tmp_path)
    warn(tmp_path, number=2)
    assert [(w["kind"], w["number"], w["waits_on"]) for w in read(tmp_path)] == [("wait", 2, "pytest")]
    warn(tmp_path, kind="deadline", at=AT - timedelta(minutes=1))
    warn(tmp_path, kind="unmeasured", at=AT + timedelta(minutes=1))
    assert [w["kind"] for w in read(tmp_path)] == ["deadline", "wait", "unmeasured"]


def test_each_project_and_exact_dispatch_reads_its_own(tmp_path):
    warn(tmp_path, number=1)
    warn(tmp_path, project="bravo", number=2)
    warn(tmp_path, dispatch="fix-a-r2", number=3)
    warn(tmp_path, dispatch="fix-a.1", number=4)
    assert [w["number"] for w in read(tmp_path)] == [1]
    assert [w["number"] for w in read(tmp_path, project="bravo")] == [2]
    assert [w["number"] for w in read(tmp_path, dispatch="fix-a-r2")] == [3]


def test_since_leaves_out_an_earlier_attempt_and_keeps_the_exact_moment(tmp_path):
    warn(tmp_path, at=AT - timedelta(seconds=1))
    warn(tmp_path, attempt=2, kind="deadline", at=AT)
    assert [w["kind"] for w in read(tmp_path, since=AT)] == ["deadline"]


@pytest.mark.parametrize("bad", ["..", "../x", "/abs", ""])
def test_an_id_that_leaves_the_folder_is_refused(tmp_path, bad):
    for call in (lambda: warn(tmp_path, dispatch=bad), lambda: warn(tmp_path, project=bad),
                 lambda: read(tmp_path, dispatch=bad)):
        with pytest.raises(AppendReceiptError):
            call()


@pytest.mark.parametrize("more", [{"kind": "other"}, {"number": 0}, {"silence_seconds": float("nan")},
                                  {"at": AT.replace(tzinfo=None)}])
def test_a_value_no_reader_accepts_is_refused(tmp_path, more):
    with pytest.raises(ValueError):
        warn(tmp_path, **more)


@pytest.mark.parametrize("command", [
    "DB_PASS" + "WORD=invented-value-123 pytest",
    "mysql --password invented-value-123",
    "pytest " + "x" * 5000,
    "echo a\nb \x1b[31m red",
])
def test_the_text_in_the_file_is_short_masked_and_one_line(tmp_path, command):
    raw = warn(tmp_path, waits_on=command).read_bytes()
    assert b"invented-value" not in raw and b"\\u001b" not in raw and b"\x1b" not in raw
    text = read(tmp_path)[0]["waits_on"]
    assert len(text) <= 200 and "\n" not in text


# V is the value; ~ is an equals sign, so that this file holds no text that looks like a secret.
FORMS = [
    "cli --password V", "cli --password~V", "cli --passwd~V", "cli --credential~V", "cli --password:V",
    "cli --token -- V", "cli --token ~ V", "cli --token > V", "cli --token --password V",
    "cli --Auth-TOKEN 'V x'", "cli --api_key \\\n V", 'cli --password "-V"', 'cli --password "--V"',
    "PASSWD~V cli", "DB_PASS~V cli", "MY_CREDENTIAL~V cli", "curl https://u:V@host/x", "curl -u u:V",
    'curl -H "X-Api-Key: V"', "sshpass -p V ssh", "mysql -pV", "echo V | docker login",
    "sshpass -p a/V", "curl -u a/V", "echo a/V | docker login", "gh secret set NAME --body a/V", "redis-cli -a a/V",
    "vault kv put x a/V", "curl hooks.example.com/services/T0/B0/V", "cli --verbose a/V", "cli -- a/V", "cli a/V",
    "cli # a/V", "cli < a/V", "curl h.com/services/V", "curl h.com/V/x", "cli /V", "cli /V/b+c", "cli ./V",
    "cli a/V/b.json",
    "cat <<EOF\npassword: V\nEOF", "cat <<EOF\npassword: |\n  V\nEOF",
]
WRAPS = ["%s", 'bash -c "%s"', "echo $(%s)", 'echo "$(%s)"', "echo `%s`", "cat <<EOF\n%s\nEOF"]


@pytest.mark.parametrize("wrap", WRAPS)
@pytest.mark.parametrize("form", FORMS)
def test_no_form_shows_the_value_anywhere(tmp_path, form, wrap):
    command = (wrap % form).replace("~", "=").replace("V", "hunter2value")
    assert "hunter2" not in repr(shown_command(command))
    assert b"hunter2" not in warn(tmp_path, waits_on=command).read_bytes()
    lines = bw.warning_lines("fix-a", read(tmp_path))
    assert lines[0].startswith("waits 65 min on ") and "hunter2" not in lines[0]


def test_state_and_dispatch_id_are_shown_whole_and_a_withheld_command_stays(tmp_path):
    dispatch = "fix-s" + "k-20261228-builder-warnings-r3"  # the masker would take this for a value
    warn(tmp_path, dispatch=dispatch, waits_on="cli 'open")
    found = read(tmp_path, dispatch=dispatch)
    assert (found[0]["state"], found[0]["waits_on"]) == ("waiting", "<command withheld>")
    line = bw.warning_lines(dispatch, found)[0]
    assert "on <command withheld> (" in line and f"vnx dispatch cancel {dispatch} --reason" in line


def test_a_command_that_is_no_text_is_refused(tmp_path):
    with pytest.raises(TypeError):
        warn(tmp_path, waits_on=5)
    path = warn(tmp_path)
    path.write_text(path.read_text().replace('"pytest"', "5"))
    assert read(tmp_path) == [bw.unreadable("bad_content")]


@pytest.mark.parametrize("content, reason", [
    ('{"schema": "builder_wa', "not_json"), ("rubbish", "not_json"), ("[]", "bad_content"),
    ('{"schema": "builder_warning/1", "project_id": "bravo"}', "foreign_content"),
])
def test_a_file_that_cannot_be_believed_is_unreadable(tmp_path, content, reason):
    warn(tmp_path).write_text(content)
    assert read(tmp_path, since=AT) == [{"kind": "unreadable", "reason": reason}]


def test_a_file_where_a_folder_is_expected_is_unreadable(tmp_path):
    (tmp_path / "dispatch_end").write_text("")
    assert [w["kind"] for w in read(tmp_path)] == ["unreadable"]


def _items(state, rows):
    buckets = bts._bucket_live_rows(rows, state / "claims", AT, {})
    bts._attach_warnings(buckets, state, "alpha")
    return {i["dispatch_id"]: i for items in buckets.values() for i in items}


def _row(dispatch):
    return (dispatch, "running", None, None, None, None, (AT - timedelta(hours=1)).isoformat())


def test_live_work_carries_warnings_and_lists_once(tmp_path, monkeypatch):
    warn(tmp_path)
    listed = []
    original = Path.iterdir
    monkeypatch.setattr(Path, "iterdir", lambda self: listed.append(self) or original(self))
    items = _items(tmp_path, [_row("fix-a")] + [_row(f"d-{n}") for n in range(49)])
    assert [w["kind"] for w in items["fix-a"]["warnings"]] == ["wait"]
    assert items["d-0"]["warnings"] == []
    assert listed.count(tmp_path / "dispatch_end" / "alpha") == 1


def test_a_reader_that_raises_is_unreadable_in_live_work(tmp_path, monkeypatch):
    def broken(*_a, **_k):
        raise RuntimeError("boom")

    monkeypatch.setattr(bw, "read_warnings", broken)
    assert _items(tmp_path, [_row("fix-a")])["fix-a"]["warnings"] == [
        {"kind": "unreadable", "reason": "reader_raised:RuntimeError"}]


def _printed(tmp_path, warnings):
    """(vnx status live work, project status) for one item in each bucket."""
    def item(name):
        return {"dispatch_id": name, "state": "running", "age_seconds": 600, "lock": "held",
                **({} if warnings is None else {"warnings": warnings})}

    live_work = {"available": True, "live": [item("d-1")], "stale": [item("d-2")], "unmeasured": [item("d-3")]}
    out = StringIO()
    with patch("sys.stdout", out):
        vs._print_live_work({"live_work": live_work})
    (tmp_path / "t0_index.json").write_text(
        bts.json.dumps({"live_work": bts._live_work_index_summary(live_work)}))
    return out.getvalue(), bps.build_project_status(tmp_path).split("\n", 1)[1]


def test_three_kinds_are_printed_and_nothing_changes_without_warnings(tmp_path):
    warn(tmp_path)
    warn(tmp_path, kind="deadline", planned_seconds=3600)
    warn(tmp_path, kind="unmeasured", silence_seconds=2400)
    for text in _printed(tmp_path, read(tmp_path)):
        for dispatch in ("d-1", "d-2", "d-3"):
            assert f'waits 65 min on pytest (warning 1); cancel with: vnx dispatch cancel {dispatch} --reason "..."' in text
        assert "runs 70 min, planned 60" in text and "silent 40 min and cannot be measured" in text
    without = _printed(tmp_path, None)
    assert without == _printed(tmp_path, [])
    assert "cancel" not in "".join(without)
    assert all("warnings unreadable: x" in t for t in _printed(tmp_path, [bw.unreadable("x")]))
