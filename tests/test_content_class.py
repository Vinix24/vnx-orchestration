"""Shared content-boundary classifier (scripts/lib/content_class.py).

Every root, HOME, the boundary file and the project registry point at tmp_path. No test reads
the real ~/.vnx, ~/.claude or ~/Personal.
"""

import json
import os
import sys
import unicodedata
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts" / "lib"))

import content_class as cc  # noqa: E402
from content_boundary_pin import pin_boundary


@pytest.fixture
def world(tmp_path, monkeypatch):
    home = tmp_path / "home"
    client_root = home / "BUSINESS" / "clients"
    personal_root = home / "Personal"
    for d in (client_root / "acme", personal_root / "health", home / "dev" / "proj-a",
              home / "dev" / "pa-engine", home / "dev" / "plain", home / "notes"):
        d.mkdir(parents=True)
    (home / "dev" / "proj-a" / ".vnx-project-id").write_text("proj-a\n")
    (home / "dev" / "pa-engine" / ".vnx-project-id").write_text("client-a-engine\n")
    (client_root / ".vnx-project-id").write_text("vincent-clients\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("VNX_PROJECT_ID", raising=False)
    token = tmp_path / "canary.token"
    token.write_text("CANARYtoken0123456789ab\n")
    boundary_file = tmp_path / "content_boundary.json"
    boundary_file.write_text(json.dumps({
        "version": 1,
        "client_roots": [str(client_root)],
        "personal_roots": [str(personal_root), "~/Desktop/Lifestyle"],
        "client_project_ids": ["client-a-engine"],
        "provider_exceptions": {"client-a-engine": ["DeepSeek"]},
        "canary_token_file": str(token),
        "canary_armed_in": [str(personal_root / "canary.md")],
    }))
    registry = tmp_path / "projects.json"
    registry.write_text(json.dumps({"projects": [
        {"project_id": "reg-proj", "path": str(home / "dev" / "plain")},
        {"project_id": "client-a-engine", "path": str(home / "dev" / "pa-registered")},
    ]}))
    (home / "dev" / "pa-registered").mkdir()
    return {
        "home": home, "client": client_root, "personal": personal_root,
        "boundary": cc.load_boundary(boundary_file), "boundary_file": boundary_file,
        "registry": registry, "token": "CANARYtoken0123456789ab",
    }


def _classify(world, path):
    return cc.classify_path(path, world["boundary"], world["registry"])


# --- load_boundary ---------------------------------------------------------------------------

def test_missing_file_is_an_explicit_unconfigured_state(tmp_path):
    boundary = cc.load_boundary(tmp_path / "nope.json")
    assert boundary.configured is False
    assert boundary.client_roots == ()


def test_unreadable_and_unsupported_files_are_unconfigured_not_exceptions(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    assert cc.load_boundary(bad).configured is False
    wrong = tmp_path / "v2.json"
    wrong.write_text(json.dumps({"version": 2, "client_roots": ["/x"]}))
    assert cc.load_boundary(wrong).configured is False


def test_env_var_points_the_default_path_at_a_test_file(world, monkeypatch):
    pin_boundary(monkeypatch, str(world["boundary_file"]))
    assert cc.load_boundary().configured is True


def test_short_canary_token_is_ignored(world, tmp_path):
    short = tmp_path / "short.token"
    short.write_text("abc123\n")
    data = json.loads(world["boundary_file"].read_text())
    data["canary_token_file"] = str(short)
    f = tmp_path / "b2.json"
    f.write_text(json.dumps(data))
    assert cc.load_boundary(f).canary_token is None


# --- classify_path ---------------------------------------------------------------------------

def test_personal_and_client_roots_win(world):
    assert _classify(world, world["personal"] / "health").cls == cc.PERSONAL
    assert _classify(world, world["client"] / "acme").cls == cc.CLIENT
    assert _classify(world, world["client"] / "acme").source == cc.SRC_CLIENT_ROOT


def test_legacy_personal_root_is_expanded_from_home(world):
    legacy = world["home"] / "Desktop" / "Lifestyle" / "x"
    assert _classify(world, legacy).cls == cc.PERSONAL


def test_roots_compare_components_not_string_prefixes(world):
    sibling = world["home"] / "BUSINESS" / "clients-old" / "x"
    sibling.mkdir(parents=True)
    assert _classify(world, sibling).cls == cc.OWN


def test_deleted_directory_still_classifies_through_its_deepest_ancestor(world):
    gone = world["client"] / "removed-client" / "deep" / "dir"
    assert not gone.exists()
    assert _classify(world, gone).cls == cc.CLIENT


def test_symlink_into_a_restricted_root_is_client(world):
    link = world["home"] / "dev" / "link-to-client"
    link.symlink_to(world["client"] / "acme")
    assert _classify(world, link).cls == cc.CLIENT


def test_marker_makes_a_fabric_project_and_carries_its_id(world):
    origin = _classify(world, world["home"] / "dev" / "proj-a" / "src" / "deeper")
    assert origin == cc.Origin(cc.FABRIC, "proj-a", cc.SRC_MARKER)


def test_marker_is_read_from_the_file_never_from_the_env(world, monkeypatch):
    monkeypatch.setenv("VNX_PROJECT_ID", "vnx-dev")
    assert _classify(world, world["home"] / "dev" / "proj-a").project_id == "proj-a"


def test_client_project_id_marker_is_client_through_the_project_id(world):
    origin = _classify(world, world["home"] / "dev" / "pa-engine")
    assert origin == cc.Origin(cc.CLIENT, "client-a-engine", cc.SRC_CLIENT_PROJECT_ID)


def test_registry_path_is_a_fabric_project(world):
    origin = _classify(world, world["home"] / "dev" / "plain" / "sub")
    assert origin == cc.Origin(cc.FABRIC, "reg-proj", cc.SRC_REGISTRY)


def test_registry_entry_for_a_client_project_id_is_client(world):
    origin = _classify(world, world["home"] / "dev" / "pa-registered")
    assert origin.cls == cc.CLIENT and origin.source == cc.SRC_CLIENT_PROJECT_ID


def test_registry_is_read_tolerantly(world, tmp_path):
    for content in ("not json", json.dumps(["list"]), json.dumps({"projects": ["x", {"path": 3}]})):
        reg = tmp_path / "r.json"
        reg.write_text(content)
        origin = cc.classify_path(world["home"] / "dev" / "plain", world["boundary"], reg)
        assert origin.cls == cc.OWN


def test_below_home_is_own_and_home_itself_is_unknown(world):
    assert _classify(world, world["home"] / "notes").cls == cc.OWN
    assert _classify(world, world["home"]).cls == cc.UNKNOWN


def test_none_root_and_tmp_are_unknown(world, tmp_path):
    assert _classify(world, None).cls == cc.UNKNOWN
    assert _classify(world, "").cls == cc.UNKNOWN
    assert _classify(world, "/").cls == cc.UNKNOWN
    assert _classify(world, tmp_path / "scratch").cls == cc.UNKNOWN


def test_root_hit_also_reports_the_marker_id_but_not_as_the_deciding_source(world):
    nested = world["client"] / "acme" / "build" / "pa-engine"
    nested.mkdir(parents=True)
    (nested / ".vnx-project-id").write_text("client-a-engine\n")
    origin = _classify(world, nested)
    assert origin.cls == cc.CLIENT
    assert origin.project_id == "client-a-engine"
    assert origin.source == cc.SRC_CLIENT_ROOT
    assert not cc.exception_applies(origin, "deepseek", world["boundary"])


# --- classify_text ---------------------------------------------------------------------------

def test_text_with_absolute_client_path_is_client(world):
    text = f"please read {world['client']}/acme/notes.md and summarise"
    hit = cc.classify_text(text, world["boundary"])
    assert hit == cc.Origin(cc.CLIENT, None, cc.SRC_TEXT_PATH)


def test_text_with_tilde_form_path_is_restricted(world):
    assert cc.classify_text("cat ~/Personal/health/log.md", world["boundary"]).cls == cc.PERSONAL
    assert cc.classify_text("see ~/BUSINESS/clients/acme/a.md.", world["boundary"]).cls == cc.CLIENT


def test_root_alone_or_glob_is_not_a_concrete_path(world):
    b = world["boundary"]
    assert cc.classify_text(f"scan {world['client']}", b) is None
    assert cc.classify_text(f"scan {world['client']}/", b) is None
    assert cc.classify_text(f"scan {world['client']}/*/notes", b) is None
    assert cc.classify_text("rg foo ~/Personal/**", b) is None


def test_sibling_directory_name_is_not_a_hit(world):
    assert cc.classify_text(f"{world['client']}-old/x/notes.md", world["boundary"]) is None


def test_personal_outranks_client_in_one_text(world):
    text = f"{world['client']}/a/b and {world['personal']}/health/c"
    assert cc.classify_text(text, world["boundary"]).cls == cc.PERSONAL


def test_canary_token_in_text_is_restricted(world):
    hit = cc.classify_text(f"leak {world['token']} here", world["boundary"])
    assert hit is not None and hit.source == cc.SRC_CANARY


def test_plain_text_and_unconfigured_boundary_give_no_hit(world, tmp_path):
    assert cc.classify_text("just a dev message", world["boundary"]) is None
    assert cc.classify_text(None, world["boundary"]) is None
    unconfigured = cc.load_boundary(tmp_path / "missing.json")
    assert cc.classify_text(f"{world['client']}/acme/x", unconfigured) is None


# --- ordering and exceptions -----------------------------------------------------------------

def test_most_restrictive_ordering():
    assert cc.most_restrictive([cc.FABRIC, cc.OWN]) == cc.OWN
    assert cc.most_restrictive([cc.OWN, cc.UNKNOWN]) == cc.UNKNOWN
    assert cc.most_restrictive([cc.UNKNOWN, cc.CLIENT, cc.FABRIC]) == cc.CLIENT
    assert cc.most_restrictive([cc.CLIENT, cc.PERSONAL]) == cc.PERSONAL
    assert cc.most_restrictive([]) == cc.UNKNOWN
    assert cc.most_restrictive([None, cc.OWN]) == cc.OWN


def test_restricted_sets():
    assert cc.DISPATCH_RESTRICTED == {cc.CLIENT, cc.PERSONAL}
    assert cc.ANALYZER_RESTRICTED == {cc.CLIENT, cc.PERSONAL, cc.UNKNOWN}


def test_allowed_exception_providers(world):
    b = world["boundary"]
    assert cc.allowed_exception_providers("client-a-engine", b) == frozenset({"deepseek"})
    assert cc.allowed_exception_providers("seocrawler-v2", b) == frozenset()
    assert cc.allowed_exception_providers(None, b) == frozenset()
    assert cc.allowed_exception_providers("client-a-engine", cc.load_boundary(Path("/nope"))) == frozenset()


def test_allowed_exception_providers_reads_the_env_boundary_by_default(world, monkeypatch):
    pin_boundary(monkeypatch, str(world["boundary_file"]))
    assert cc.allowed_exception_providers("client-a-engine") == frozenset({"deepseek"})


def test_exception_never_covers_glm_or_kimi(world):
    origin = cc.Origin(cc.CLIENT, "client-a-engine", cc.SRC_CLIENT_PROJECT_ID)
    b = world["boundary"]
    assert cc.exception_applies(origin, "deepseek", b)
    assert not cc.exception_applies(origin, "glm", b)
    assert not cc.exception_applies(origin, "kimi", b)
    assert not cc.exception_applies(cc.Origin(cc.CLIENT, "client-a-engine", cc.SRC_CLIENT_ROOT),
                                    "deepseek", b)


# --- registry fallback: the most specific entry decides (fix-forward round 5 on PR #2032) ------

def _registry(world, entries, client_ids=("client-x-id",)):
    """Write a registry of (project_id, path) pairs and a boundary that knows the client ids."""
    world["registry"].write_text(json.dumps({"projects": [
        {"project_id": pid, "path": str(path)} for pid, path in entries]}))
    world["boundary_file"].write_text(json.dumps({
        "version": 1,
        "client_roots": [str(world["client"])],
        "personal_roots": [str(world["personal"])],
        "client_project_ids": list(client_ids),
    }))
    world["boundary"] = cc.load_boundary(world["boundary_file"])


def _nested(world):
    broad = world["home"] / "dev" / "broad"
    nested = broad / "client-x"
    (nested / "src").mkdir(parents=True)
    (broad / "other").mkdir()
    return broad, nested


def test_g1_nested_client_checkout_wins_over_a_broad_entry_listed_first(world):
    broad, nested = _nested(world)
    _registry(world, [("proj-broad", broad), ("client-x-id", nested)])
    origin = _classify(world, nested / "src")
    assert (origin.cls, origin.project_id, origin.source) == (
        cc.CLIENT, "client-x-id", cc.SRC_CLIENT_PROJECT_ID)


def test_g2_file_order_does_not_matter(world):
    broad, nested = _nested(world)
    _registry(world, [("client-x-id", nested), ("proj-broad", broad)])
    origin = _classify(world, nested / "src")
    assert (origin.cls, origin.project_id, origin.source) == (
        cc.CLIENT, "client-x-id", cc.SRC_CLIENT_PROJECT_ID)


def test_g3_path_below_the_broad_entry_only_stays_fabric(world):
    broad, nested = _nested(world)
    _registry(world, [("proj-broad", broad), ("client-x-id", nested)])
    origin = _classify(world, broad / "other")
    assert (origin.cls, origin.project_id, origin.source) == (
        cc.FABRIC, "proj-broad", cc.SRC_REGISTRY)


def test_g4_same_path_with_a_client_id_listed_second_is_client(world):
    broad, _ = _nested(world)
    _registry(world, [("proj-broad", broad), ("client-x-id", broad)])
    origin = _classify(world, broad / "other")
    assert (origin.cls, origin.project_id, origin.source) == (
        cc.CLIENT, "client-x-id", cc.SRC_CLIENT_PROJECT_ID)


def test_g4b_same_path_with_two_fabric_ids_gives_the_first(world):
    broad, _ = _nested(world)
    _registry(world, [("proj-first", broad), ("proj-second", broad)])
    origin = _classify(world, broad / "other")
    assert (origin.cls, origin.project_id, origin.source) == (
        cc.FABRIC, "proj-first", cc.SRC_REGISTRY)


@pytest.mark.parametrize("order", [(0, 1, 2), (2, 1, 0), (1, 2, 0), (1, 0, 2)])
def test_g5_three_levels_the_deepest_containing_entry_decides(world, order):
    dev = world["home"] / "dev"
    broad = dev / "broad"
    deep = broad / "client-x"
    (deep / "src").mkdir(parents=True)
    levels = [("proj-dev", dev), ("proj-broad", broad), ("client-x-id", deep)]
    _registry(world, [levels[i] for i in order])
    assert _classify(world, dev / "plain").project_id == "proj-dev"
    assert _classify(world, broad).project_id == "proj-broad"
    assert _classify(world, deep / "src").project_id == "client-x-id"


# --- every spelling of a restricted folder (OI-3464) --------------------------------------------

SPELLINGS = {
    "upper": str.upper,
    "lower": str.lower,
    "nfd": lambda s: unicodedata.normalize("NFD", s),
    "upper-nfd": lambda s: unicodedata.normalize("NFD", s.upper()),
}
ROOTS = [("Office/Ren\u00e9e", cc.CLIENT), ("Priv\u00e9", cc.PERSONAL)]
spelled = pytest.mark.parametrize("spelling", SPELLINGS)
each_root = pytest.mark.parametrize("root, cls", ROOTS)


@pytest.fixture
def office(tmp_path, monkeypatch):
    """A client root the boundary file names through a symlink, a personal root, and a registry."""
    home = tmp_path / "home"
    for name in ("Office", "Desktop", "dev/Acme-Site", "dev/Tool"):
        (home / name).mkdir(parents=True)
    (home / "Desktop" / "OFFICE").symlink_to(home / "Office")
    monkeypatch.setenv("HOME", str(home))
    boundary_file = tmp_path / "boundary.json"
    boundary_file.write_text(json.dumps({
        "version": 1, "client_roots": ["~/Desktop/OFFICE/Ren\u00e9e"], "personal_roots": ["~/Priv\u00e9"],
        "client_project_ids": ["acme-site"], "provider_exceptions": {"acme-site": ["deepseek"]},
        "own_message_senders": [{"dir": "~/Office/Ren\u00e9e/op", "decision": "B-20261223-0a1b2c3d"}]}))
    registry = tmp_path / "projects.json"
    registry.write_text(json.dumps({"projects": [
        {"project_id": "acme-site", "path": str(home / "dev" / "Acme-Site")},
        {"project_id": "acme-site", "path": str(tmp_path / "outside" / "Acme-Site")},
        {"project_id": "tool", "path": str(home / "dev" / "Tool")}]}))
    return {"home": home, "boundary": cc.load_boundary(boundary_file), "registry": registry}


@spelled
@each_root
@pytest.mark.parametrize("below", ["", "/xx/deep"])
@pytest.mark.parametrize("exists", [True, False])
def test_a_restricted_root_keeps_its_class_in_every_spelling(office, spelling, root, cls, below, exists):
    if exists:
        (office["home"] / (root + below)).mkdir(parents=True)
    path = office["home"] / SPELLINGS[spelling](root + below)
    assert _classify(office, path).cls == cls


@spelled
@each_root
@pytest.mark.parametrize("prefix", ["{home}", "~", "$HOME", "${{HOME}}"])
@pytest.mark.parametrize("sentence", ["please read {} and summarise", 'cat "{}"', "cat '{}'"])
def test_a_text_names_a_restricted_root_in_every_spelling(office, spelling, root, cls, prefix, sentence):
    path = f"{prefix.format(home=office['home'])}/{SPELLINGS[spelling](root)}/xx/plan.md"
    assert cc.classify_text(sentence.format(path), office["boundary"]) == cc.Origin(cls, None, cc.SRC_TEXT_PATH)


@pytest.mark.parametrize("prefix", ["{home}", "~", "$HOME", "${{HOME}}"])
@pytest.mark.parametrize("name", ["Desktop/OFFICE/Ren\u00e9e", "desktop/office/rene\u0301e"])
def test_a_text_names_the_root_through_the_symlink_of_the_boundary_file(office, prefix, name):
    text = f"see {prefix.format(home=office['home'])}/{name}/xx/plan.md."
    assert cc.classify_text(text, office["boundary"]).cls == cc.CLIENT


def test_a_glob_before_a_concrete_path_does_not_hide_it(office):
    text = "scan ~/Priv\u00e9/*:$HOME/Priv\u00e9/xx/log.md"
    assert cc.classify_text(text, office["boundary"]).cls == cc.PERSONAL


@pytest.mark.parametrize("base", ["home/dev", "outside"])
def test_a_registered_client_in_other_capitals_is_client_without_an_exception(office, base):
    origin = _classify(office, office["home"].parent / base / "ACME-site" / "src")
    assert origin == cc.Origin(cc.CLIENT, "acme-site", cc.SRC_REGISTRY)
    assert not cc.exception_applies(origin, "deepseek", office["boundary"])


def test_the_class_never_drops_and_a_grant_stays_exact(office):
    """(path or text, answer of main before OI-3464, answer now)."""
    home, b = office["home"], office["boundary"]
    for name, before, now in [
        ("Office/Ren\u00e9e/xx", cc.CLIENT, cc.CLIENT), ("OFFICE/ren\u00e9e/xx", cc.OWN, cc.CLIENT),
        ("Priv\u00e9/xx", cc.PERSONAL, cc.PERSONAL), ("PRIV\u00c9/xx", cc.OWN, cc.PERSONAL),
        ("Office/Ren\u00e9e-old/x", cc.OWN, cc.OWN), ("Priv\u00e9e/x", cc.OWN, cc.OWN),
        ("dev/Acme-Site", cc.CLIENT, cc.CLIENT), ("dev/acme-site", cc.OWN, cc.CLIENT),
        ("dev/Tool/src", cc.FABRIC, cc.FABRIC), ("dev/TOOL/src", cc.OWN, cc.OWN),
        ("../elsewhere", cc.UNKNOWN, cc.UNKNOWN),
    ]:
        assert cc._RANK[now] >= cc._RANK[before]
        assert _classify(office, home / name).cls == now, name
    for text, before, now in [
        ("~/Office/Ren\u00e9e/x", cc.CLIENT, cc.CLIENT), ("~/OFFICE/REN\u00c9E/x", None, cc.CLIENT),
        (f"{home}/Priv\u00e9/x", cc.PERSONAL, cc.PERSONAL), ("$HOME/Priv\u00e9/x", None, cc.PERSONAL),
        ("~/Office/Ren\u00e9e-old/x", None, None), ("$HOME/PRIV\u00c9E/x", None, None),
        ("~/PRIV\u00c9/*/x", None, None), ("$HOME/PRIV\u00c9/", None, None), ("/srv/priv\u00e9/x", None, None),
    ]:
        assert cc._RANK.get(now, 0) >= cc._RANK.get(before, 0)
        assert getattr(cc.classify_text(text, b), "cls", None) == now, text
    assert cc.sender_may_declare_own(home / "Office/Ren\u00e9e/op", boundary=b) is True
    assert cc.sender_may_declare_own(home / "OFFICE/REN\u00c9E/OP", boundary=b) is False
    assert cc.exception_applies(_classify(office, home / "dev/Acme-Site"), "deepseek", b) is True


def test_a_boundary_built_by_hand_needs_no_written_roots(office):
    by_hand = cc.Boundary(configured=True, client_roots=(office["home"] / "Office" / "Ren\u00e9e",))
    assert by_hand.written_roots == ()
    assert cc.classify_text("~/OFFICE/REN\u00c9E/xx", by_hand).cls == cc.CLIENT


def test_a_home_directory_that_is_the_filesystem_root_still_matches(monkeypatch):
    monkeypatch.setenv("HOME", "/")
    by_hand = cc.Boundary(configured=True, personal_roots=(Path("/srv-x/Diary"),))
    for text in ("/srv-x/Diary/a", "/SRV-X/diary/a", "~/srv-x/diary/a"):
        assert cc.classify_text(text, by_hand).cls == cc.PERSONAL


# --- the second macOS spelling of a path --------------------------------------------------------

DATA = "/System/Volumes/Data"
PREFIXES = [DATA, DATA.upper(), DATA.lower(), DATA * 2]


@pytest.fixture
def macos(monkeypatch):
    monkeypatch.setattr(cc, "_MACOS", True, raising=False)


@pytest.mark.parametrize("prefix", PREFIXES)
def test_every_class_is_the_same_in_the_second_spelling(world, macos, prefix):
    home = world["home"]
    for path, cls in [
        (world["client"] / "acme", cc.CLIENT), (world["client"] / "gone" / "deep", cc.CLIENT),
        (world["personal"] / "health", cc.PERSONAL), (world["personal"] / "gone", cc.PERSONAL),
        (home / "dev" / "pa-engine", cc.CLIENT), (home / "dev" / "pa-registered" / "gone", cc.CLIENT),
        (home / "dev" / "proj-a" / "src", cc.FABRIC), (home / "dev" / "plain", cc.FABRIC),
        (home / "notes", cc.OWN), (home, cc.UNKNOWN), (Path("/nowhere/x"), cc.UNKNOWN), (Path("/"), cc.UNKNOWN),
    ]:
        first = _classify(world, path)
        assert first.cls == cls, path
        assert _classify(world, f"{prefix}{path}") == first, path


@pytest.mark.parametrize("prefix", PREFIXES)
def test_a_boundary_registry_and_home_in_the_second_spelling_are_the_same(world, macos, monkeypatch, prefix):
    data = json.loads(world["boundary_file"].read_text())
    for key in ("client_roots", "personal_roots"):
        data[key] = [prefix + os.path.expanduser(root) for root in data[key]]
    world["boundary_file"].write_text(json.dumps(data))
    world["registry"].write_text(json.dumps({"projects": [
        {"project_id": "client-a-engine", "path": f"{prefix}{world['home']}/dev/pa-registered"}]}))
    monkeypatch.setenv("HOME", f"{prefix}{world['home']}")
    boundary = world["boundary"] = cc.load_boundary(world["boundary_file"])
    for name, cls in [("BUSINESS/clients", cc.CLIENT), ("Personal", cc.PERSONAL), ("dev/pa-registered", cc.CLIENT),
                      ("notes", cc.OWN)]:
        path = f"{world['home']}/{name}/x/plan.md"
        assert _classify(world, path).cls == cls
        if cls != cc.OWN and name != "dev/pa-registered":
            for text in (path, prefix + path, path.upper(), f"~/{name}/x/plan.md"):
                assert cc.classify_text(f"read {text} now", boundary).cls == cls, text


@pytest.mark.parametrize("prefix", PREFIXES)
def test_a_text_in_the_second_spelling_names_the_root(world, macos, prefix):
    for root, cls in ((world["client"], cc.CLIENT), (world["personal"], cc.PERSONAL)):
        for text in (f"read {prefix}{root}/x/a.md", f'cat "{prefix}{str(root).upper()}/x"'):
            assert cc.classify_text(text, world["boundary"]).cls == cls
            assert {o.cls for o in cc._text_origins(text, world["boundary"])} == {cls}
    assert cc.classify_text(f"read {prefix}{world['home']}/notes/a.md", world["boundary"]) is None


def test_a_written_symlink_root_in_the_second_spelling_is_found_in_the_first(office, macos, tmp_path):
    file = tmp_path / "second.json"
    file.write_text(json.dumps({"version": 1, "client_roots": [f"{DATA}{office['home']}/Desktop/OFFICE/x"]}))
    assert cc.classify_text(f"see {office['home']}/Desktop/OFFICE/x/a.md", cc.load_boundary(file)).cls == cc.CLIENT


def test_a_link_to_its_own_second_spelling_ends(world, macos):
    link = world["client"] / "round"
    link.symlink_to(f"{DATA}{link}")
    assert _classify(world, link).cls == cc.CLIENT


def test_only_the_whole_prefix_at_the_start_counts(world, macos):
    for path in ("/System/Volumes/Data2", "/System/Volumes", "/x/System/Volumes/Data"):
        assert _classify(world, f"{path}{world['client']}/acme").cls == cc.UNKNOWN


def test_on_another_host_the_second_spelling_is_an_ordinary_folder(world, monkeypatch):
    path = Path(f"{DATA}/srv-x/clients/a")  # on no disk, so a Mac gives the same answer as Linux
    boundary = cc.Boundary(configured=True, client_roots=(Path("/srv-x/clients"),))
    for macos, real, cls in ((False, path, cc.UNKNOWN), (True, Path("/srv-x/clients/a"), cc.CLIENT)):
        monkeypatch.setattr(cc, "_MACOS", macos, raising=False)
        assert cc._real(path) == real
        assert cc.classify_path(path, boundary, world["registry"]).cls == cls
