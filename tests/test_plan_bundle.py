"""The plan bundle and its one digest (ADR-131, decision 6, O7), with invented content in ``tmp_path``."""
import copy
import importlib.util
import json
import os
import re
from dataclasses import fields, replace

import pytest

P = importlib.import_module("plan_bundle") if importlib.util.find_spec("plan_bundle") else None
SECRET, A, B = "sk-" + "invented" * 3, "a" * 64, "b" * 64
FIXED = "8d4836789c73683338320ea3f22929420d2986e0ba83fc21ed90f14d93e6567c"  # of data(), computed by hand from the rules
ONE = {"track_id": "one", "title": "Caf\u00e9", "goal": "It runs\nand stays up", "plan_scope": "architecture",
       "plan_question": "Which store?", "horizon": "now", "priority": "P1", "depends_on": [], "deliverable": {
           "title": "The store", "task_class": "01_code_generation", "output_kind": "pr", "dispatch_paths": ["src/a.py", "src/b.py"]}}
TWO = {**ONE, "track_id": "two", "plan_scope": "light", "plan_question": "", "depends_on": ["one"]}
NEW = {  # another good value for every field of the canonical form
    "project_id": "other", "read_digest": B, "sources[0].name": "z.md", "sources[0].sha256": B, "plan": "Other",
    "tracks[0].track_id": "zero", "tracks[1].depends_on": [], "tracks[0].horizon": "later", "tracks[0].plan_scope": "light",
    "tracks[0].deliverable.task_class": "06_design", "tracks[0].deliverable.output_kind": "doc", **{
        f"tracks[0].{name}": "Other" for name in ("title", "goal", "plan_question", "priority", "deliverable.title")},
    "tracks[0].deliverable.dispatch_paths": ["src/a.py"]}
ALSO = {"tracks[0].track_id": {"tracks[1].depends_on": ["zero"]}, "tracks[0].plan_scope": {"tracks[0].plan_question": ""}}


@pytest.fixture(autouse=True)
def _there():
    assert P, "scripts/lib/plan_bundle.py is not there"


def put(root, place, value):
    *way, last = [int(part) if part.isdigit() else part for part in re.findall(r"\w+", place)]
    for part in way:
        root = root[part]
    root[last] = value


def data(changes=()):
    found = copy.deepcopy({"schema": "plan-bundle/1", "project_id": "proj", "read_digest": None, "plan": "# Plan\n\nFirst one.",
                           "sources": [{"name": "notes.md", "sha256": A}, {"name": "a.md", "sha256": B}], "tracks": [ONE, TWO]})
    for place, value in dict(changes).items():
        put(found, place, value)
    return found


def make(**changes):
    return P.Bundle(**data(changes))


def refused(call, code, field):
    with pytest.raises(P.SetupRefused) as caught:
        call()
    assert (caught.value.code, caught.value.field) == (code, field)
    assert SECRET not in str(caught.value) and caught.value.__suppress_context__


def test_the_digest_of_one_fixed_bundle():
    form = data({"sources": data()["sources"][::-1]})
    assert P.canonical(make()) == json.dumps(form, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    assert P.digest(make()) == FIXED


def test_the_same_meaning_has_one_digest_and_the_order_of_tracks_is_meaning():
    same = make(**{"plan": "# Plan\r\n\rFirst one.", "tracks[0].title": "Cafe\u0301", "sources": data()["sources"][::-1] * 2,
                   "tracks[0].deliverable.dispatch_paths": ["src/b.py", "src/a.py", "src/b.py"]})
    turned = P.Bundle(**{**data(), "tracks": [dict(reversed(one.items())) for one in data()["tracks"]]})
    assert P.digest(same) == P.digest(turned) == FIXED != P.digest(make(tracks=[TWO, ONE]))


def test_each_field_is_in_the_digest_and_each_but_read_digest_in_the_gate_text(monkeypatch):
    def names(cls, place=""):
        return [name for f in fields(cls) for name in (names(P._NESTED[f.name], f"{place}{f.name}.")
                if f.name in P._NESTED else [place + f.name])]
    assert sorted({re.sub(r"\[\d\]", "", place) for place in NEW} | {"schema"}) == sorted(names(P.Bundle))
    for place, value in NEW.items():
        other = make(**{place: value, **ALSO.get(place, {})})
        assert P.digest(other) != FIXED, place
        assert (P.gate_text(other) == P.gate_text(make())) is (place == "read_digest"), place
    before = P.gate_text(make())
    monkeypatch.setattr(P, "SCHEMA", "plan-bundle/2")
    assert P.gate_text(make(schema="plan-bundle/2")) != before and FIXED not in before


@pytest.mark.parametrize("place", ["plan", "sources[0].name", "tracks[0].deliverable.dispatch_paths[0]", *(
    f"tracks[0].{name}" for name in ("title", "goal", "plan_question", "priority", "deliverable.title"))])
def test_a_text_cannot_imitate_the_structure(place):
    def structure(bundle):
        return [line for line in P.gate_text(bundle).split("\n") if not line.startswith(P.MARK)]
    short = {"tracks": [ONE]}
    real, whole = P.gate_text(make()), P.gate_text(make(**short))
    for tail in ("\n## Track 2", "\n" + real[real.index("## tracks[1]"):], "\n" + P.MARK + "x", "\n"):
        fake = make(**short, **{place: "x" + tail})
        assert structure(fake) == structure(make(**short)) and P.gate_text(fake) not in (real, whole)


@pytest.mark.parametrize("place, value, field", [
    *((place, bad, place) for place in NEW if place[-5:] not in ("_path", "paths", "ds_on") for bad in (7, True, [SECRET], SECRET + "\x07")),
    *((place, SECRET, place) for place in ("schema", "read_digest", "sources[0].sha256", "tracks[0].plan_scope", "tracks[1].horizon",
      "tracks[0].deliverable.task_class", "tracks[0].deliverable.output_kind", "sources", "tracks", "tracks[1]", "tracks[1].depends_on")),
    *((place, " \n", place) for place in ("plan", "sources[0].name", "tracks[0].track_id", "tracks[0].title", "tracks[0].goal",
      "tracks[0].plan_question", "tracks[0].priority", "tracks[0].deliverable.title")),
    *(("tracks[0].deliverable.dispatch_paths", ["src", bad], "tracks[0].deliverable.dispatch_paths[1]")
      for bad in ("/etc/" + SECRET, "src/../../" + SECRET, "src\\" + SECRET, "C:" + SECRET, "", 7)),
    *(("plan", SECRET + char, "plan") for char in "\t\x85\u2028\u202e\ud800"), ("project_id", "Not/Good", "project_id"),
    ("tracks[0].track_id", "../" + SECRET, "tracks[0].track_id"), ("tracks[1].track_id", "one", "tracks[1].track_id"),
    ("tracks[1].plan_question", SECRET, "tracks[1].plan_question"), ("tracks", [], "tracks"), ("tracks[1].title", None, "tracks[1].title"),
    ("tracks[0]." + SECRET.replace("-", "_"), "x", "tracks[0]"), ("tracks[1]", {"track_id": SECRET}, "tracks[1].title")])
def test_bundle_invalid(place, value, field):
    refused(lambda: make(**{place: value}), "bundle_invalid", field)


@pytest.mark.parametrize("track, on, code", [(1, ["one", SECRET], "unknown"), (0, ["two"], "cycle"), (1, ["two"], "cycle")])
def test_dependencies(track, on, code):
    refused(lambda: make(**{f"tracks[{track}].depends_on": on}), f"dependency_{code}", f"tracks[{track}].depends_on")


def test_store_and_load(tmp_path):
    folder = P.store(make(read_digest=B), tmp_path)
    before = [(one.name, one.stat()[:7]) for one in sorted(folder.iterdir())]
    assert P.store(make(read_digest=B), tmp_path) == folder == tmp_path / "intake" / P.digest(make(read_digest=B))
    assert [(one.name, one.stat()[:7]) for one in sorted(folder.iterdir())] == before
    assert P.load(folder, "proj") == make(read_digest=B) and [name for name, *_ in before] == ["manifest.json", "plan.md", "tracks.json"]
    refused(lambda: P.load(folder, "proj2"), "project_differs", "project_id")
    refused(lambda: P.load(folder.rename(tmp_path / A), "proj"), "digest_differs", "folder")


@pytest.mark.parametrize("name, old, new, code, field", [
    ("plan.md", "First", "Second", "digest_differs", "digest"), ("tracks.json", "It runs", "It walks", "digest_differs", "digest"),
    ("manifest.json", FIXED, A, "digest_differs", "digest"), ("manifest.json", B, A, "digest_differs", "digest"),
    ("manifest.json", r'text_sha256": "\w+', f'text_sha256": "{A}', "digest_differs", "gate_text_sha256"),
    ("manifest.json", '"digest"', '"digest": "x", "digest"', "bundle_invalid", "digest"),
    ("manifest.json", '"digest"', '"other"', "bundle_invalid", "digest"), ("manifest.json", '"proj"', "NaN", "bundle_invalid", "project_id"),
    ("tracks.json", '"goal"', f'"goal": "{SECRET}", "goal"', "bundle_invalid", "tracks[0].goal"),
    ("tracks.json", '"P1"', "9" * 5000, "bundle_invalid", "tracks[0].priority"),
    ("manifest.json", r"\{", f'{{"{SECRET}": "x",', "bundle_invalid", "manifest.json"),
    ("tracks.json", r"\[", SECRET, "bundle_unreadable", "tracks.json"), ("manifest.json", r"\{", "", "bundle_unreadable", "manifest.json")])
def test_a_folder_that_was_changed(tmp_path, name, old, new, code, field):
    folder = P.store(make(), tmp_path)
    text, count = re.subn(old, lambda _: new, (folder / name).read_text("utf-8"), count=1)
    assert count and (folder / name).write_text(text, "utf-8")
    refused(lambda: P.load(folder, "proj"), code, field)
    refused(lambda: P.store(make(), tmp_path), "digest_differs", "folder")


@pytest.mark.parametrize("name", ["plan.md", "tracks.json", "manifest.json"])
def test_a_file_that_is_gone_a_link_a_pipe_or_no_text(tmp_path, name):
    folder = P.store(make(), tmp_path)
    kept = (folder / name).rename(tmp_path / "kept")
    for act in (lambda one: None, lambda one: one.symlink_to(kept), os.mkfifo, os.mkdir, lambda one: one.write_bytes(b"\xff")):
        act(folder / name)
        for call in (lambda: P.load(folder, "proj"), lambda: P.store(make(), tmp_path)):
            refused(call, "bundle_unreadable", name)
        if os.path.lexists(folder / name):
            (folder / name).rmdir() if act is os.mkdir else (folder / name).unlink()
    (tmp_path / "link").symlink_to(folder)
    refused(lambda: P.load(tmp_path / "link", "proj"), "bundle_unreadable", "folder")


def test_a_write_that_stops_and_two_writers(tmp_path, monkeypatch):
    write, rename = P.atomic_write_text, os.rename

    def full(path, text):
        write(path, text) if path.name != "manifest.json" else exec("raise OSError(28, 'full')")
    monkeypatch.setattr(P, "atomic_write_text", full)
    with pytest.raises(OSError):
        P.store(make(), tmp_path)
    assert list((tmp_path / "intake").iterdir()) == []
    monkeypatch.setattr(P, "atomic_write_text", write)

    def second(old, new):  # the other writer finishes between the check and the rename
        monkeypatch.setattr(P.os, "rename", rename)
        P.store(make(), tmp_path)
        rename(old, new)
    monkeypatch.setattr(P.os, "rename", second)
    assert P.load(P.store(make(), tmp_path), "proj") == make()
    assert [one.name for one in (tmp_path / "intake").iterdir()] == [FIXED]


def test_the_differences():
    three = {**TWO, "track_id": "three", "depends_on": []}
    assert P.difference(make(), make(read_digest=B)) == "" and P.not_read(make(), make(read_digest=B)) == ()
    assert P.difference(make(), make(**{"tracks[0].goal": "It runs\nfast"})) == (
        "track one: changed\n  goal:\n    -and stays up\n    +fast\n")
    assert P.difference(make(), make(**{"tracks[1].depends_on": [], "plan": "# Plan\n"})) == (
        "bundle: changed\n  plan:\n    -First one.\ntrack two: changed\n  depends_on:\n    -\"one\"\n")
    added, gone = P.difference(make(), make(tracks=[ONE, three, TWO])), P.difference(make(), make(tracks=[ONE]))
    assert added.startswith("track three: added\n  track_id:\n    +three\n") and "\n    -" not in added and "another order" not in added
    assert gone.startswith("track two: gone\n  track_id:\n    -two\n") and "\n    +" not in gone
    assert P.difference(make(), make(tracks=[TWO, ONE])) == "tracks: another order\n    -one, two\n    +two, one\n"
    for place, value in NEW.items():
        assert bool(P.difference(make(), make(**{place: value, **ALSO.get(place, {})}))) is (place != "read_digest"), place
    # a track, or a deliverable with another title, needs a new reading; another goal is a change only
    three = replace(make().tracks[1], track_id="three")
    assert P.not_read(make(), replace(make(), tracks=(three, *make().tracks))) == ("tracks[0]",)
    assert P.not_read(make(), make(**{"tracks[1].deliverable.title": "Another"})) == ("tracks[1].deliverable",)
    assert P.not_read(make(), make(**{"tracks[0].goal": "Other"}, tracks=[ONE])) == ()
