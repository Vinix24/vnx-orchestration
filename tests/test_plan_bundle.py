"""The plan bundle and its one digest (ADR-131, decision 6, O7), with invented content in ``tmp_path``."""
import copy
import importlib.util
import json
import os
import re
from dataclasses import fields, replace

import pytest

P = importlib.import_module("plan_bundle") if importlib.util.find_spec("plan_bundle") else None
SECRET, A, B, DLV = "sk-" + "invented" * 3, "a" * 64, "b" * 64, "tracks[0].deliverable."
FIXED = "8d4836789c73683338320ea3f22929420d2986e0ba83fc21ed90f14d93e6567c"  # of make(), computed apart from a text typed by hand
ONE = {"track_id": "one", "title": "Caf\u00e9", "goal": "It runs\nand stays up", "plan_scope": "architecture",
       "plan_question": "Which store?", "horizon": "now", "priority": "P1", "depends_on": [], "deliverable": {
           "title": "The store", "task_class": "01_code_generation", "output_kind": "pr", "dispatch_paths": ["src/a.py", "src/b.py"]}}
TWO = {**ONE, "track_id": "two", "plan_scope": "light", "plan_question": "", "depends_on": ["one"]}
BASE = {"schema": "plan-bundle/1", "project_id": "proj", "read_digest": None, "plan": "# Plan\n\nFirst one.",
        "sources": [{"name": "notes.md", "sha256": A}, {"name": "a.md", "sha256": B}], "tracks": [ONE, TWO]}
FREE = ["plan", "sources[0].name", DLV + "title", *(f"tracks[0].{name}" for name in ("title", "goal", "plan_question", "priority"))]
NEW = {place: {place: value} for place, value in {  # another good value for every field of the canonical form
    **dict.fromkeys(FREE, "Other"), "project_id": "other", "read_digest": B, "sources[0].sha256": B, "tracks[0].horizon": "later",
    "tracks[0].track_id": "zero", "tracks[0].plan_scope": "light", "tracks[1].depends_on": [], DLV + "task_class": "06_design",
    DLV + "output_kind": "doc", DLV + "dispatch_paths": ["src/a.py"]}.items()}
NEW["tracks[0].track_id"]["tracks[1].depends_on"], NEW["tracks[0].plan_scope"]["tracks[0].plan_question"] = [], ""


def make(changes=(), **more):
    assert P, "scripts/lib/plan_bundle.py is not there"
    data = json.loads(json.dumps(BASE))  # a deepcopy would keep the one deliverable that both tracks share
    for place, value in {**dict(changes), **more}.items():
        *way, last = [int(part) if part.isdigit() else part for part in re.findall(r"\w+", place)]
        root = data
        for part in way:
            root = root[part]
        root[last] = copy.deepcopy(value)
    return P.Bundle(**data)


def refused(call, code, field):
    with pytest.raises(P.SetupRefused) as caught:
        call()
    assert (caught.value.code, caught.value.field) == (code, field)
    assert SECRET not in str(caught.value) and caught.value.__suppress_context__


def test_the_same_meaning_has_one_digest_and_the_order_of_tracks_is_meaning():
    same = make({"plan": "# Plan\r\n\rFirst one.", "tracks[0].title": "Cafe\u0301", "sources": BASE["sources"][::-1] * 2,
                 DLV + "dispatch_paths": ["src/b.py", "src/a.py", "src/b.py"], "tracks[1]": dict(reversed(TWO.items()))})
    assert P.digest(make()) == P.digest(same) == FIXED != P.digest(make(tracks=[TWO, {**ONE}]))
    assert P.canonical(same) == json.dumps({**BASE, "sources": BASE["sources"][::-1]}, sort_keys=True, separators=(",", ":"),
                                           ensure_ascii=False).encode()


def test_each_field_is_in_the_digest_the_gate_text_and_the_difference_but_read_digest(monkeypatch):
    def names(cls):
        return [name for f in fields(cls) for name in (
            [f"{f.name}.{one}" for one in names(P._NESTED[f.name])] if f.name in P._NESTED else [f.name])]
    before = make()
    assert sorted(names(P.Bundle)) == sorted({re.sub(r"\[\d\]", "", place) for place in NEW} | {"schema"})
    for place, changes in NEW.items():
        other, silent = make(changes), place == "read_digest"
        assert P.digest(other) != FIXED and (P.gate_text(other) == P.gate_text(before)) is silent, place
        assert (P.difference(before, other) == "") is silent, place
    monkeypatch.setattr(P, "SCHEMA", "plan-bundle/2")
    assert P.gate_text(make(schema="plan-bundle/2")) != P.gate_text(before) and FIXED not in P.gate_text(before)


@pytest.mark.parametrize("place", [*FREE, DLV + "dispatch_paths[0]"])
def test_a_text_cannot_imitate_the_structure(place):
    real, plain = P.gate_text(make()), P.gate_text(make(tracks=[ONE]))
    for tail in ("## tracks[1]", real[real.index("## tracks[1]"):], P.MARK + "x", ""):
        fake = P.gate_text(make({"tracks": [ONE], place: "x\n" + tail}))
        one, two = ([line for line in text.split("\n") if not line.startswith(P.MARK)] for text in (fake, plain))
        assert one == two and fake not in (real, plain)


@pytest.mark.parametrize("place, value, field", [
    *((place, bad, place) for place in NEW if place[-3:] not in ("ths", "_on") for bad in (7, True, [SECRET], SECRET + "\x07")),
    *((place, SECRET, place) for place in ("schema", "read_digest", "sources[0].sha256", "tracks[0].plan_scope", "tracks[1].horizon",
      DLV + "task_class", DLV + "output_kind", "sources", "tracks", "tracks[1]", "tracks[1].depends_on")),
    *((place, " \n", place) for place in (*FREE, "tracks[0].track_id")), *(("plan", SECRET + char, "plan") for char in "\t\x85\u2028\u202e\ud800"),
    *((DLV + "dispatch_paths", ["src", bad], DLV + "dispatch_paths[1]")
      for bad in ("/etc/" + SECRET, "src/../../" + SECRET, "src\\" + SECRET, "C:" + SECRET, "", 7)),
    ("project_id", "Not/Good", "project_id"), ("tracks[0].track_id", "../" + SECRET, "tracks[0].track_id"), ("tracks", [], "tracks"),
    ("tracks[1].track_id", "one", "tracks[1].track_id"), ("tracks[1].plan_question", SECRET, "tracks[1].plan_question"),
    ("tracks[0].sk_invented", "x", "tracks[0]"), ("tracks[1]", {"track_id": SECRET}, "tracks[1].title")])
def test_bundle_invalid(place, value, field):
    refused(lambda: make({place: value}), "bundle_invalid", field)


def test_dependencies():
    for track, on, code in ((1, ["one", SECRET], "dependency_unknown"), (0, ["two"], "dependency_cycle"), (1, ["two"], "dependency_cycle")):
        refused(lambda: make({f"tracks[{track}].depends_on": on}), code, f"tracks[{track}].depends_on")


def test_store_and_load(tmp_path):
    bundle = make(read_digest=B)
    folder = P.store(bundle, tmp_path)
    before = {one.name: one.stat() for one in (folder, *folder.iterdir())}
    assert P.store(bundle, tmp_path) == folder == tmp_path / "intake" / P.digest(bundle) and P.load(folder, "proj") == bundle
    assert set(before) == {folder.name, "manifest.json", "plan.md", "tracks.json"} and all(
        before[one.name].st_mtime_ns == one.stat().st_mtime_ns for one in (folder, *folder.iterdir()))
    refused(lambda: P.load(folder, "proj2"), "project_differs", "project_id")
    refused(lambda: P.load(folder.rename(tmp_path / A), "proj"), "digest_differs", "folder")


@pytest.mark.parametrize("name, old, new, code, field", [
    ("plan.md", "First", "Second", "digest_differs", "digest"), ("tracks.json", "It runs", "It walks", "digest_differs", "digest"),
    ("manifest.json", FIXED, A, "digest_differs", "digest"), ("manifest.json", B, A, "digest_differs", "digest"),
    ("manifest.json", r'text_sha256": "\w+', f'text_sha256": "{A}', "digest_differs", "gate_text_sha256"),
    ("manifest.json", '"digest"', '"digest": "x", "digest"', "bundle_invalid", "digest"),
    ("manifest.json", '"digest"', '"other"', "bundle_invalid", "digest"), ("manifest.json", '"proj"', "NaN", "bundle_invalid", "project_id"),
    ("manifest.json", r"\{", f'{{"{SECRET}": "x",', "bundle_invalid", "manifest.json"),
    ("tracks.json", '"goal"', f'"goal": "{SECRET}", "goal"', "bundle_invalid", "tracks[0].goal"),
    ("tracks.json", '"P1"', "9" * 5000, "bundle_invalid", "tracks[0].priority"),
    ("tracks.json", r"\[", SECRET, "bundle_unreadable", "tracks.json"), ("manifest.json", r"\{", "", "bundle_unreadable", "manifest.json")])
def test_a_folder_that_was_changed(tmp_path, name, old, new, code, field):
    folder = P.store(make(), tmp_path)
    text, count = re.subn(old, lambda _: new, (folder / name).read_text("utf-8"), count=1)
    assert count and (folder / name).write_text(text, "utf-8")
    refused(lambda: P.load(folder, "proj"), code, field)
    refused(lambda: P.store(make(), tmp_path), "digest_differs", "folder")


@pytest.mark.parametrize("name", ["plan.md", "tracks.json", "manifest.json"])
@pytest.mark.parametrize("act", [lambda one, kept: None, lambda one, kept: one.symlink_to(kept), lambda one, kept: os.mkfifo(one),
                                 lambda one, kept: one.mkdir(), lambda one, kept: one.write_bytes(b"\xff")])
def test_a_file_that_is_gone_a_link_a_pipe_a_folder_or_no_text(tmp_path, name, act):
    folder = P.store(make(), tmp_path)
    (tmp_path / "link").symlink_to(folder)
    refused(lambda: P.load(tmp_path / "link", "proj"), "bundle_unreadable", "folder")
    act(folder / name, (folder / name).rename(tmp_path / "kept"))
    refused(lambda: P.load(folder, "proj"), "bundle_unreadable", name)
    refused(lambda: P.store(make(), tmp_path), "bundle_unreadable", name)


def test_a_write_that_stops_and_two_writers(tmp_path, monkeypatch):
    bundle, write, rename = make(), P.atomic_write_text, os.rename

    def second(old, new):  # the other writer finishes between the check and the rename
        monkeypatch.setattr(P.os, "rename", rename)
        P.store(bundle, tmp_path)
        rename(old, new)
    monkeypatch.setattr(P, "atomic_write_text", lambda path, text: write(path if path.name != "manifest.json" else tmp_path, text))
    with pytest.raises(OSError):
        P.store(bundle, tmp_path)
    assert list((tmp_path / "intake").iterdir()) == []
    monkeypatch.setattr(P, "atomic_write_text", write)
    monkeypatch.setattr(P.os, "rename", second)
    assert P.load(P.store(bundle, tmp_path), "proj") == bundle and os.listdir(tmp_path / "intake") == [FIXED]


def test_the_differences_and_what_needs_a_new_reading():
    read, three = make(), {**TWO, "track_id": "three", "depends_on": []}
    assert P.difference(read, make({"tracks[0].goal": "It runs\nfast"})) == (
        "track one: changed\n  goal:\n    -and stays up\n    +fast\n")
    assert P.difference(read, make({"tracks[1].depends_on": [], "plan": "# Plan\n"})) == (
        "bundle: changed\n  plan:\n    -First one.\ntrack two: changed\n  depends_on:\n    -\"one\"\n")
    more, less = make(tracks=[ONE, three, TWO]), make(tracks=[ONE])
    assert P.difference(read, more).startswith("track three: added\n  track_id:\n    +three\n")
    assert P.difference(read, less).startswith("track two: gone\n  track_id:\n    -two\n")
    assert P.difference(read, make(tracks=[TWO, ONE])) == "tracks: another order\n    -one, two\n    +two, one\n"
    assert (P.not_read(read, more), P.not_read(read, less), P.not_read(read, replace(read, read_digest=B))) == (("tracks[1]",), (), ())
    assert P.not_read(read, make({"tracks[1].deliverable.title": "Another"})) == ("tracks[1].deliverable",)
