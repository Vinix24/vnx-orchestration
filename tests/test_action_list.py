"""``vnx action list`` (ADR-118 decision 12): a ledger that cannot be read is never an empty box."""
from types import SimpleNamespace

import pytest
from test_action_cli import TOKEN, home, ledger, no, projects, setting  # noqa: F401  home is a fixture
from test_action_ledger import ID, SHA, al, at, json, lines
from test_action_repair import NEWER, mend, now

import action_cli
import action_ledger_write as w

ALL, ONE, OPEN, BOTH = ("--all",), ("--project", "proj-a"), ["approve", "reject", "done_by_hand"], ["done_by_hand", "dead_letter"]
LINES = {"approve": f"vnx action decide {ID} --project proj-a --decision approve",
         "reject": "\n".join(f'vnx action decide {ID} --project proj-a --decision reject --{one} --reason "<text>"'
                             for one in ("revise", "drop")),
         "done_by_hand": f'vnx action resolve {ID} --project proj-a --outcome done_by_hand --reason "<text>"'}


def made(road, project="proj-a", **offered):
    """The bytes of a road of ``test_action_ledger``, with other fields in its first offer."""
    own = al.proposal_id(project, "k-1")
    road = [{**line, "project_id": project, "proposal_id": own} for line in lines(road)]
    road[0].update({"chain_id": own, **offered})
    return b"".join(map(al.encode, road))


@pytest.fixture
def ask(home, monkeypatch, capfdbinary):  # noqa: F811
    def run(*argv, when=now(10)):
        monkeypatch.setattr(action_cli, "datetime", SimpleNamespace(now=lambda _zone: when))
        code, out = action_cli.main(["list", *argv]), json.loads(capfdbinary.readouterr().out)
        assert (out.pop("contract"), out.pop("ok")) == ("vnx-action/1", code == 0)
        return code, out
    return run


@pytest.mark.parametrize("kind", ["damaged", "newer", "rights", "symlink", "folder"])
def test_a_ledger_that_cannot_be_read_is_never_an_empty_box(home, ask, kind):  # noqa: F811
    bad, reason = ledger(home, "proj-b"), f"ledger_{kind if kind in ('damaged', 'newer') else 'unreadable'}"
    bad.write_bytes({"damaged": b"x\n", "newer": NEWER}.get(kind, b""))
    if kind in ("symlink", "folder"):
        bad.unlink()
    {"rights": lambda: bad.chmod(0), "folder": bad.mkdir, "symlink": lambda: bad.symlink_to("x")}.get(kind, bool)()
    code, out = ask("--project", "proj-b")
    assert (code, out["code"], out["items"], out["open_total"]) == (78, reason, [], None)
    source, seq = *out["sources"], None if reason == "ledger_unreadable" else 1
    assert source.items() >= {"read": "unknown", "reason": reason, "open_total": None, "last_seq": seq}.items()
    ledger(home).write_bytes(made("offer"))
    code, out = ask(*ALL)
    assert (code, [one["proposal_id"] for one in out["items"]], out["open_total"]) == (0, [ID], None)
    assert [one["open_total"] for one in out["sources"]] == [1, None] and out["sources"][1] == source


def test_the_first_bad_source_that_is_not_off_gives_the_code(home, ask, monkeypatch):  # noqa: F811
    ledger(home).write_bytes(b"x\n")
    ledger(home, "proj-b").write_bytes(NEWER)
    assert ask(*ALL)[1]["code"] == "ledger_damaged"
    setting(ledger(home).parent, {"VNX_BUSINESS": "off"}, "proj-a")
    code, out = ask(*ALL)
    assert (code, out["code"], out["sources"][0]["reason"]) == (78, "ledger_newer", "ledger_damaged")
    ledger(home).write_bytes(made("offer approve claim"))  # a claim that is open must be able to end
    ledger(home, "proj-b").unlink()
    code, out = ask(*ALL, when=now(30))
    assert (code, out["open_total"], out["items"][0]["state"], out["sources"][0]["mode"]) == (0, 1, "unknown", "off")
    real = w.at_now
    monkeypatch.setattr(w, "at_now", lambda path, own, when: real(path, own, when) if own == "proj-a" else 1 / 0)
    assert (ask(*ALL)[0], ask(*ALL)[1]["code"], len(ask(*ALL)[1]["items"])) == (1, "internal_error", 1)


def test_no_ledger_is_zero_and_makes_no_file(home, ask):  # noqa: F811
    before = sorted(home.rglob("*"))
    source = {"project_id": "proj-a", "read": "read", "reason": None, "mode": "shadow", "open_total": 0, "last_seq": 0,
              "last_repair": None, "proof": None}
    assert ask(*ONE) == (0, {"items": [], "sources": [source], "open_total": 0}) and sorted(home.rglob("*")) == before


@pytest.mark.parametrize("state, road, choices", [
    ("open", "offer", OPEN), ("open", "offer approve void", OPEN[1:]), ("approved", "offer approve", []), ("claimed", "offer approve claim", []),
    ("unknown", "lost", BOTH), ("executed", "rule claim done", None), ("rejected", "offer reject", None),
    ("expired", "offer expire", None), ("dead_letter", "rule claim fail", None), ("done_by_hand", "offer hand", None)])
def test_each_state_with_its_decisions_and_command(home, ask, state, road, choices):  # noqa: F811
    ledger(home).write_bytes(made(road))
    when = now(40 if state == "expired" else 10)
    want = "\n".join(map(LINES.get, choices)) if state == "open" else LINES["done_by_hand"].replace("hand", "hand|dead_letter")
    item, = ask(*ONE, "--closed", when=when)[1]["items"]
    assert (item["state"], item["decisions"]) == (state, choices or [])
    assert item["command"] == (want if choices else None)
    out = ask(*ONE, when=when)[1]
    assert (out["items"], out["open_total"]) == ([] if choices is None else [item], int(bool(choices)))


@pytest.mark.parametrize("road, limit, before, after", [
    ("offer", 30, ("open", None, OPEN), ("expired", "clock_passed", [])),
    ("offer approve", 30, ("approved", None, []), ("open", "approval_lapsed", OPEN)),
    ("rule claim", 30, ("claimed", None, []), ("unknown", "lease_passed", BOTH)),
    ("rule", 121, ("approved", None, []), ("approved", "not_claimed", BOTH)),
    ("rule void", 121, ("open", "content_changed", []), ("open", "content_changed", BOTH))])
def test_the_clocks_count_at_that_moment_and_nothing_is_written(home, ask, road, limit, before, after):  # noqa: F811
    setting(ledger(home).parent, {"VNX_ACTION_UNCLAIMED_H": "2"}, "proj-a")
    data = made(road, **({} if road == "offer" else {"expires_at": None}))
    ledger(home).write_bytes(data)
    for second, want in ((-1, before), (0, after)):
        item, = ask(*ONE, "--closed", when=now(limit, second))[1]["items"]
        assert (item["state"], item["reason"], item["decisions"]) == want and ledger(home).read_bytes() == data
    assert (item["state_since"] == at(30)) == (limit == 30)


def test_a_clock_that_went_back_is_partial_with_the_items(home, ask):  # noqa: F811
    ledger(home).write_bytes(made("offer"))
    assert ask(*ONE, when=now(-4))[1]["open_total"] == 1
    code, out = ask(*ONE, when=now(-5, 59))
    assert (code, out["open_total"], out["items"][0]["state"]) == (0, None, "open")
    assert [out["sources"][0][name] for name in ("read", "reason", "last_seq")] == ["partial", "clock_went_back", 1]


def test_a_secret_is_masked_ids_are_whole_lost_values_are_null_and_the_order_is_by_time(home, ask):  # noqa: F811
    ledger(home).write_bytes(made("offer", content_ref=TOKEN, description=f"Do {TOKEN}", ts=at(5)))
    ledger(home, "proj-b").write_bytes(made("offer", "proj-b"))
    out = ask(*ALL)[1]
    assert [one["project_id"] for one in out["items"]] == ["proj-b", "proj-a"] and TOKEN not in json.dumps(out)
    whole = {"proposal_id": ID, "chain_id": ID, "content_sha256": SHA, "ts": at(5), "expires_at": at(30),
             "content_ref": "<secret>", "class": "outward"}
    assert whole.items() <= out["items"][1].items()
    ledger(home).write_bytes(made("offer").replace(b'"seq":1', b'"seq":x'))
    mend(ledger(home), "damaged")
    out = ask(*ONE, when=now(20))[1]
    assert (out["items"][0]["class"], out["open_total"], out["sources"][0]["last_repair"]) == (None, 1, at(20))


def test_the_arguments_the_registry_and_a_folder_without_a_row(home, ask):  # noqa: F811
    for argv in ((), (*ONE, *ALL), ("--project",)):
        assert ask(*argv) == no("input_invalid")
    assert ask("--project", "proj-z") == no("project_unknown")
    ledger(home, "proj-b").write_bytes(made("offer", "proj-b"))
    projects(home, proj_a=home / "gone")
    code, out = ask(*ALL)
    assert (code, out["open_total"], out["items"], out["sources"][1]["reason"]) == (0, None, [], "project_unknown")
    projects(home)
    assert (ask(*ALL)[0], ask(*ALL)[1]["code"]) == (2, "project_unknown")
    ledger(home, "proj-b").unlink()
    assert ask(*ALL) == (0, {"items": [], "sources": [], "open_total": 0})
    registry = home / ".vnx/projects.json"
    for text in ("{", "{}", '{"projects": null}', '{"projects": [{}]}', '{"projects": [{"project_id": "../x"}]}', ""):
        registry.write_text(text) if text else registry.unlink()
        assert ask(*ALL) == no("project_unknown")
