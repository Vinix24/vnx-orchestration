"""The plan bundle of the intake (ADR-131, decision 6): one digest over what is read, approved and published.

It computes and checks: it asks no model, opens no database and publishes nothing. A :class:`Bundle` that
exists is valid and normal, because building one is the one place where every rule of the canonical form is applied.
"""
from __future__ import annotations

import difflib
import graphlib
import hashlib
import json
import ntpath
import os
import re
import stat
import tempfile
import unicodedata
from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields, is_dataclass, make_dataclass
from pathlib import Path
from typing import Any, Dict, Iterator, List, NoReturn, Optional, Tuple

import plan_scope
import smart_router
import tracks as tracks_lib
from atomic_io import atomic_write_text
from dispatch_spec import _ID_RE as TRACK_ID_RE  # the id of a track as the door takes it; the DB itself has no rule
from launcher_state import _sync_folder
from setup_steps import SetupRefused
from vnx_ids import PROJECT_ID_RE
from vnx_paths import refuse_real_central_store_write_under_test_runner

SCHEMA, MARK, TURNS = "plan-bundle/1", "    | ", ("LRE", "RLE", "LRO", "RLO", "PDF", "LRI", "RLI", "FSI", "PDI")
PLAN, TRACKS, MANIFEST = "plan.md", "tracks.json", "manifest.json"


@dataclass(frozen=True, order=True)
class Source:
    name: str
    sha256: str


@dataclass(frozen=True)
class Deliverable:
    title: str
    task_class: str
    output_kind: str
    dispatch_paths: Tuple[str, ...]


@dataclass(frozen=True)
class Track:
    track_id: str
    title: str
    goal: str
    plan_scope: str
    plan_question: str  # empty for a light track
    horizon: str
    priority: str
    depends_on: Tuple[str, ...]
    deliverable: Deliverable


@dataclass(frozen=True)
class Bundle:
    """The canonical form. It takes JSON data or the classes above, and refuses what ADR-131 refuses."""
    schema: str
    project_id: str
    read_digest: Optional[str]
    sources: Tuple[Source, ...]
    plan: str
    tracks: Tuple[Track, ...]

    def __post_init__(self) -> None:
        for field in fields(self):
            object.__setattr__(self, field.name, _value(field.name, getattr(self, field.name), field.name))
        _check_tracks(self.tracks)


_Manifest = make_dataclass("_Manifest", "schema project_id read_digest sources digest gate_text_sha256".split())


class _Pairs(list):
    """A JSON object as it stood in the file, so that a double key is still there to refuse."""


def _inside(path: str) -> bool:
    outside = path.startswith("/") or "\\" in path or ".." in path.split("/") or ntpath.splitdrive(path)[0]
    return bool(path.strip()) and not outside


_sha256, _any = re.compile(r"[0-9a-f]{64}").fullmatch, lambda text: True
_NESTED = {"sources": Source, "tracks": Track, "deliverable": Deliverable}
_LISTS = ("sources", "tracks", "depends_on", "dispatch_paths")
_RULES = {  # what the text of a field must be; the closed lists are those of their owners
    "schema": lambda v: v == SCHEMA, "project_id": PROJECT_ID_RE.fullmatch, "read_digest": _sha256, "plan": str.strip,
    "name": str.strip, "sha256": _sha256, "digest": _sha256, "gate_text_sha256": _sha256,
    "track_id": TRACK_ID_RE.fullmatch, "title": str.strip, "goal": str.strip, "priority": str.strip,
    "plan_scope": plan_scope.PLAN_SCOPES.__contains__, "horizon": tracks_lib.VALID_HORIZONS.__contains__,
    "plan_question": _any, "depends_on": _any,  # both are judged in _check_tracks
    "task_class": smart_router.TASK_CLASSES.__contains__, "output_kind": tracks_lib.VALID_OUTPUT_KINDS.__contains__,
    "dispatch_paths": _inside}


def _refuse(code: str, place: str) -> NoReturn:
    raise SetupRefused(code, place) from None  # a cause could hold a value of the input


def _value(name: str, value: Any, place: str, whole: bool = True) -> Any:
    """One field in its normal form. ``whole`` is False for one item of a list."""
    if name in _LISTS and whole:
        if type(value) not in (list, tuple):  # a _Pairs is an object, not a list
            _refuse("bundle_invalid", place)
        items = [_value(name, item, f"{place}[{index}]", False) for index, item in enumerate(value)]
        return tuple(items if name == "tracks" else sorted(set(items)))
    if name in _NESTED:
        return _object(_NESTED[name], value, place + ".")
    if name == "read_digest" and value is None:
        return None
    text = unicodedata.normalize("NFC", re.sub("\r\n?", "\n", value)) if isinstance(value, str) else ""
    # Refused: a control character, another line end than \n, half a character, and one that turns the reading order.
    if not isinstance(value, str) or not _RULES[name](text) or any(
            unicodedata.category(char) in ("Cc", "Cs", "Zl", "Zp") or unicodedata.bidirectional(char) in TURNS
            for char in text.replace("\n", "")):
        _refuse("bundle_invalid", place)
    return text


def _object(cls: type, value: Any, start: str) -> Any:
    """``start`` stands before the name of each field; an unknown key is input too, so only its object is named."""
    value = vars(value) if isinstance(value, cls) else value
    pairs = list(value.items()) if isinstance(value, Mapping) else value if isinstance(value, _Pairs) else [(None, None)]
    given, names = [key for key, _ in pairs], [field.name for field in fields(cls)]
    wrong = next((start + name for name in names if given.count(name) != 1), None)  # missing or double
    if given == [None] or wrong or len(given) != len(names):
        _refuse("bundle_invalid", (given != [None] and wrong) or start.rstrip(".") or MANIFEST)
    return cls(**{name: _value(name, item, start + name) for name, item in pairs})


def _check_tracks(tracks: Tuple[Track, ...]) -> None:
    """What one field cannot say by itself."""
    if not tracks:  # a plan that publishes nothing would read as already published
        _refuse("bundle_invalid", "tracks")
    ids = [track.track_id for track in tracks]
    for index, track in enumerate(tracks):
        if track.track_id in ids[:index]:
            _refuse("bundle_invalid", f"tracks[{index}].track_id")
        if plan_scope.question_refusal(track.plan_scope, track.plan_question or None):
            _refuse("bundle_invalid", f"tracks[{index}].plan_question")
    for index, track in enumerate(tracks):
        if not set(track.depends_on) <= set(ids):
            _refuse("dependency_unknown", f"tracks[{index}].depends_on")
    try:
        graphlib.TopologicalSorter({track.track_id: track.depends_on for track in tracks}).prepare()
    except graphlib.CycleError as exc:
        _refuse("dependency_cycle", f"tracks[{min(map(ids.index, exc.args[1]))}].depends_on")


def canonical(bundle: Bundle) -> bytes:
    return json.dumps(asdict(bundle), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def digest(bundle: Bundle) -> str:
    return hashlib.sha256(canonical(bundle)).hexdigest()


def _lines(place: str, value: Any) -> List[str]:
    """Each line of an input text gets MARK in front, so no text can write a line of the structure."""
    if is_dataclass(value):
        parts = [_lines(f"{place}.{field.name}", getattr(value, field.name)) for field in fields(value)]
        return ["", f"## {place}", *sum(parts, [])]
    if not value:
        return [f"{place}: (empty)"]
    if isinstance(value, tuple):
        return sum((_lines(f"{place}[{index}]", item) for index, item in enumerate(value)), [])
    return [f"{place}:", *(MARK + line for line in value.split("\n"))]


def gate_text(bundle: Bundle) -> str:
    """Every field except ``read_digest``, for a person and a model. It names no digest of a bundle."""
    lines = ["# Project plan", f"A line that starts with '{MARK}' is text of the input. Every other line is not."]
    for field in fields(bundle):
        if field.name != "read_digest":
            lines += _lines(field.name, getattr(bundle, field.name))
    return "\n".join(lines) + "\n"


def _files(bundle: Bundle) -> Dict[str, str]:
    data = asdict(bundle)
    plan, tracks = data.pop("plan"), data.pop("tracks")
    data.update(digest=digest(bundle), gate_text_sha256=hashlib.sha256(gate_text(bundle).encode("utf-8")).hexdigest())
    return {PLAN: plan, TRACKS: json.dumps(tracks, indent=2, ensure_ascii=False),
            MANIFEST: json.dumps(data, indent=2, ensure_ascii=False)}


def _read(folder: Path) -> Dict[str, str]:
    """The three files of one folder; a link, also for the folder itself, is never followed."""
    found, place = {}, "folder"
    try:
        held = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for place in (PLAN, TRACKS, MANIFEST):
                with open(place, "rb", opener=lambda name, flags: os.open(  # NONBLOCK: a pipe must not hold the reader
                        name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=held)) as file:
                    if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                        _refuse("bundle_unreadable", place)
                    found[place] = file.read().decode("utf-8")
        finally:
            os.close(held)
    except (OSError, UnicodeDecodeError):
        _refuse("bundle_unreadable", place)
    return found


def _json(text: str, place: str) -> Any:
    try:  # a number stays a number for the rules to refuse, whatever its length
        return json.loads(text, object_pairs_hook=_Pairs, parse_int=lambda digits: 0)
    except (ValueError, RecursionError):
        _refuse("bundle_unreadable", place)


def store(bundle: Bundle, state_dir: Path) -> Path:
    """Write ``intake/<digest>/`` whole or not at all. A disk that refuses the write raises its ``OSError``."""
    name, files = digest(bundle), _files(bundle)
    folder = (intake := Path(state_dir) / "intake") / name
    refuse_real_central_store_write_under_test_runner(folder)
    if not os.path.lexists(folder):
        intake.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".new-", dir=intake) as scratch:
            new = Path(scratch) / name
            for file, text in files.items():
                atomic_write_text(new / file, text)
            _sync_folder(new)
            try:
                os.rename(new, folder)
            except OSError:
                if not os.path.lexists(folder):  # otherwise another writer was first, and its folder is judged below
                    raise
        _sync_folder(intake)
    if _read(folder) != files:
        _refuse("digest_differs", "folder")
    return folder


def load(folder: Path, project_id: str) -> Bundle:
    """The bundle of a folder, after everything that can be computed was computed again."""
    folder = Path(os.path.abspath(folder))
    files = _read(folder)
    manifest = _object(_Manifest, _json(files[MANIFEST], MANIFEST), "")
    bundle = Bundle(manifest.schema, manifest.project_id, manifest.read_digest, manifest.sources,
                    files[PLAN], _json(files[TRACKS], TRACKS))
    if bundle.project_id != project_id:
        _refuse("project_differs", "project_id")
    computed = json.loads(_files(bundle)[MANIFEST])
    for place, given, right in (("digest", manifest.digest, computed["digest"]), ("folder", folder.name, computed["digest"]),
                                ("gate_text_sha256", manifest.gate_text_sha256, computed["gate_text_sha256"])):
        if given != right:
            _refuse("digest_differs", place)
    return bundle


def _flat(value: Any, start: str = "") -> Iterator[Tuple[str, List[str]]]:
    """Each field with its lines; an item of a list is one line of JSON."""
    for field in fields(value):
        item, name = getattr(value, field.name), start + field.name
        if is_dataclass(item):
            yield from _flat(item, name + ".")
        elif isinstance(item, tuple):
            yield name, [json.dumps(asdict(one) if is_dataclass(one) else one, ensure_ascii=False) for one in item]
        else:
            yield name, item.split("\n") if item else []


def _changes(old: Optional[Any], new: Optional[Any], skip: Tuple[str, ...] = ()) -> List[str]:
    """Per field the lines that went (``-``) and came (``+``)."""
    before, after = (dict(_flat(one)) if one else {} for one in (old, new))
    lines: List[str] = []
    for name in (name for name in (after or before) if name not in skip):
        found = list(difflib.unified_diff(before.get(name, []), after.get(name, []), n=0, lineterm=""))[2:]
        lines += [f"  {name}:", *(f"    {line}" for line in found if line[0] in "-+")] if found else []
    return lines


def difference(read: Bundle, corrected: Bundle) -> str:
    """What went and came between two bundles; empty when only ``read_digest`` differs."""
    old, new = ({track.track_id: track for track in one.tracks} for one in (read, corrected))
    lines = _changes(read, corrected, skip=("read_digest", "tracks"))
    lines = ["bundle: changed", *lines] if lines else []
    for name in [*new, *(name for name in old if name not in new)]:
        if old.get(name) != new.get(name):
            word = "added" if name not in old else "gone" if name not in new else "changed"
            lines += [f"track {name}: {word}", *_changes(old.get(name), new.get(name))]
    before, after = [name for name in old if name in new], [name for name in new if name in old]
    if before != after:
        lines += ["tracks: another order", "    -" + ", ".join(before), "    +" + ", ".join(after)]
    return "\n".join(lines) + "\n" if lines else ""


def not_read(read: Bundle, corrected: Bundle) -> Tuple[str, ...]:
    """The places in ``corrected`` of each track, and each deliverable by its title, that ``read`` did not have."""
    old = {track.track_id: track.deliverable.title for track in read.tracks}
    return tuple(f"tracks[{index}]" + (".deliverable" if track.track_id in old else "")
                 for index, track in enumerate(corrected.tracks) if old.get(track.track_id) != track.deliverable.title)
