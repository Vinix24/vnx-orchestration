"""A session of or about a client on the refusal list is not analysed (OI-3651). Every list is written in tmp_path."""

import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_analyzer_accounts import _reasons, _tool_call, accounts  # noqa: E402,F401
from test_analyzer_inhoudsgrens import (  # noqa: E402,F401
    ConversationAnalyzer, DeepAnalyzer, Spies, _by_session, _run, _write_session, da_module, world,
)
import content_class  # noqa: E402

NAME, DOMAIN, FOLDER = "Example Client", "example-client.test", "example-client"
NO_FOLDER, NO_FOLDER_DOMAIN = "Sample Buyer", "sample-buyer.test"


def _rule(name=NAME, domain=DOMAIN, consent="nee"):
    return (f"  - naam: {name}\n    domeinen: [{domain}]\n    toestemming: {consent}\n"
            f"    datum: 2026-01-01\n    grond: agreement, article 1\n")


def _list(*rules):
    return "versie: 1\nregels:\n" + "".join(rules)


def _name_list(world, value):
    data = json.loads(world["boundary_file"].read_text())
    world["boundary_file"].write_text(json.dumps(data | {"client_refusal_list": value}))


@pytest.fixture
def listed(accounts):
    """The ``accounts`` world with a refused client in group-a and a list that names it."""
    path = accounts["tmp"] / "refusals.yaml"
    folder = accounts["groups"]["group-a"] / FOLDER
    folder.mkdir()
    path.write_text(_list(_rule()))
    _name_list(accounts, str(path))
    return {**accounts, "list": path, "refused": folder}


def _beacon(world, monkeypatch):
    """Run the CLI and give back the status and details it puts in the beacon."""
    import importlib.util

    import health_beacon
    spec = importlib.util.spec_from_file_location(
        "analyzer_cli", Path(__file__).resolve().parent.parent / "scripts" / "conversation_analyzer.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    written = {}

    class Beacon:
        def __init__(self, *args, **kwargs):
            pass

        def heartbeat(self, status, details):
            written.update(status=status, details=details)

    monkeypatch.setattr(health_beacon, "HealthBeacon", Beacon)
    monkeypatch.setattr(cli, "DB_PATH", world["db"])
    monkeypatch.setattr(sys, "argv", ["conversation_analyzer.py"])
    assert cli.main() == 0
    return written


@pytest.fixture
def digests(monkeypatch, tmp_path):
    from conversation_analyzer import generator
    monkeypatch.setattr(generator, "VNX_BASE", tmp_path / "base")
    return lambda: "".join(p.read_text() for p in (tmp_path / "base").glob("reports/nightly/*.md"))


def test_a_refused_folder_starts_nothing_and_the_group_goes_on(listed):
    listed["session"]("s-no", listed["refused"])
    listed["session"]("s-other", listed["groups"]["group-a"])
    stats = _run(listed)
    assert listed["started"]() == {"s-other": listed["second"]}
    assert _reasons(listed) == {"s-no": "client_refused", "s-other": None}
    assert stats.account_counts == {"client_refused": 1, "row 1 -> ~/.claude-second": 1}
    assert stats.deep_restricted_claude == 1


PLACES = {
    "first": lambda word: {"texts": (f"about {word}",)},
    "middle": lambda word: {"texts": (*["hello"] * 20, f"about {word}", *["hello"] * 20)},
    "cut": lambda word: {"texts": ("x " * 97 + f" {word}",)},
    "tool": lambda word: {"extra_records": (_tool_call(f"/work/{word}"),)},
    "tool_line": lambda word: {"extra_records": (_tool_call(f"first line\n{word} notes"),)},
}
SPELLINGS = [NAME, "example-client", "EXAMPLE_CLIENT", "/work/exampleclient/notes", "Éxample  Client",
             "Exam​ple Client", DOMAIN, f"mail.{DOMAIN}",
             "Example\n            Client", "Example\r\n\t\t> Client", "**Example** **Client**",
             "Example " + "-" * 50 + " Client",
             "file:///w/Example%20Client/x", r'printf "a\nExample Client"', "25%Example Client"]


def _open_session(world, sid, **kwargs):
    _write_session(world["projects"], f"-{sid}", sid, cwd=world["fabric"], **kwargs)


@pytest.mark.parametrize("place,word", [(place, NAME) for place in PLACES]
                         + [("first", word) for word in SPELLINGS[1:]])
def test_an_own_session_that_names_the_client_asks_no_lane(listed, monkeypatch, place, word):
    monkeypatch.setattr(da_module, "llm_strategy", lambda: "deepseek-harness")
    _open_session(listed, "s-own", **PLACES[place](word))
    with Spies() as spies:
        _run(listed)
    assert not (spies.claude.called or spies.deepseek.called or spies.ollama.called)
    assert _reasons(listed) == {"s-own": "client_refused"}


def test_another_word_and_a_yes_hold_nothing_back(listed, monkeypatch):
    listed["list"].write_text(_list(_rule(), _rule("Other Firm", "other-firm.test", "ja")))
    monkeypatch.setattr(da_module, "llm_strategy", lambda: "deepseek-harness")
    _open_session(listed, "s-own", texts=("exampleclients and Other Firm at other-firm.test, example and client",))
    with Spies() as spies:
        stats = _run(listed)
    assert spies.sessions(spies.deepseek) == ["s-own"]
    assert stats.account_counts == {}


def test_a_changed_answer_holds_for_the_next_session_and_the_next_run(listed, monkeypatch):
    listed["list"].write_text(_list(_rule(consent="ja")))
    for sid, size in (("s-1", 3), ("s-2", 1)):  # the larger transcript goes first
        listed["session"](sid, listed["refused"], "hello " * 100 * size)
    asked = []

    def turn_to_no(prompt, **_kwargs):
        asked.append(prompt)
        listed["list"].write_text(_list(_rule()))
        return da_module.LLMOutcome("ok", text='{"suggestions": []}')

    monkeypatch.setattr(DeepAnalyzer, "_try_claude_max", staticmethod(turn_to_no))
    _run(listed)
    assert len(asked) == 1
    assert _reasons(listed) == {"s-1": None, "s-2": "client_refused"}
    listed["list"].write_text(_list(_rule(consent="ja")))
    _run(listed)
    assert len(asked) == 2
    assert _reasons(listed) == {"s-1": None, "s-2": None}


GOOD = _list(_rule())
UNUSABLE = {
    "missing": None,
    "directory": "<dir>",
    "empty": "",
    "not_yaml": "versie: [",
    "version_true": GOOD.replace("versie: 1", "versie: true"),
    "version_2": GOOD.replace("versie: 1", "versie: 2"),
    "no_rules": "versie: 1\n",
    "rules_text": "versie: 1\nregels: none\n",
    "rule_text": "versie: 1\nregels: [none]\n",
    "no_name": GOOD.replace("naam", "name"),
    "empty_name": GOOD.replace(f"naam: {NAME}", "naam: '--'"),
    "no_domains": GOOD.replace(f"[{DOMAIN}]", "[]"),
    "domains_text": GOOD.replace(f"[{DOMAIN}]", DOMAIN),
    "domain_without_letter": GOOD.replace(f"[{DOMAIN}]", "['.']"),
    "consent_missing": GOOD.replace("toestemming: nee", "other: nee"),
    "consent_null": GOOD.replace("toestemming: nee", "toestemming:"),
    "consent_unknown": GOOD.replace("toestemming: nee", "toestemming: maybe"),
    "consent_boolean": GOOD.replace("toestemming: nee", "toestemming: false"),
    "doubled_field": GOOD + "    naam: Other Firm\n",
    "no_such_date": GOOD.replace("2026-01-01", "2026-02-30"),
    "no_pyyaml": GOOD,
}


@pytest.mark.parametrize("form", [*UNUSABLE, "key_relative", "key_number", "key_null", "boundary_broken"])
def test_an_unusable_list_starts_nothing_and_warns_once(listed, monkeypatch, capsys, form):
    listed["session"]("s-client", listed["groups"]["group-b"])
    listed["session"]("s-own", listed["fabric"])
    if form == "no_pyyaml":
        monkeypatch.setitem(sys.modules, "yaml", None)
    if form in UNUSABLE:
        listed["list"].unlink()
        if UNUSABLE[form] == "<dir>":
            listed["list"].mkdir()
        elif UNUSABLE[form] is not None:
            listed["list"].write_text(UNUSABLE[form])
    elif form == "boundary_broken":
        listed["boundary_file"].write_text("{")
    else:
        _name_list(listed, {"key_relative": "refusals.yaml", "key_number": 5, "key_null": None}[form])
    _run(listed)
    assert listed["started"]() == {}
    assert set(_reasons(listed).values()) == {"refusal_list_unusable"}
    out = capsys.readouterr().out
    assert len([line for line in out.splitlines() if "WARNING" in line and "refusal_list_unusable:" in line]) == 1
    assert NAME not in out and DOMAIN not in out


@pytest.mark.parametrize("unlisted", [False, True])
def test_an_incomplete_list_holds_every_client_session(listed, monkeypatch, unlisted):
    if unlisted:  # the client folders cannot be listed: no folder is found, also not one that is there
        real = Path.iterdir

        def refuse(folder):
            if folder == listed["client"].resolve():
                raise PermissionError("no access")
            return real(folder)

        monkeypatch.setattr(Path, "iterdir", refuse)
    else:
        listed["list"].write_text(_list(_rule(), _rule(NO_FOLDER, NO_FOLDER_DOMAIN)))
    listed["session"]("s-client", listed["groups"]["group-b"])
    listed["session"]("s-named", listed["fabric"], f"read {listed['groups']['group-b']}/notes.md")
    listed["session"]("s-own", listed["fabric"])
    listed["session"]("s-domain", listed["fabric"], f"mail {DOMAIN}")
    _run(listed)
    assert listed["started"]() == {"s-own": None}
    assert _reasons(listed) == {"s-client": "refusal_list_incomplete", "s-named": "refusal_list_incomplete",
                                "s-own": None, "s-domain": "client_refused"}


@pytest.mark.parametrize("rules", [None, _list()])
def test_an_unreadable_transcript_on_the_open_path_waits_only_with_a_list(listed, monkeypatch, rules):
    if rules is None:
        data = json.loads(listed["boundary_file"].read_text())
        del data["client_refusal_list"]
        listed["boundary_file"].write_text(json.dumps(data))
    else:
        listed["list"].write_text(_list(_rule()))

    def unreadable(path):
        raise PermissionError("no access")
        yield

    monkeypatch.setattr(DeepAnalyzer, "_iter_transcript_lines", staticmethod(unreadable))
    listed["session"]("s-own", listed["fabric"])
    _run(listed)
    assert listed["started"]() == {}
    assert _reasons(listed) == {"s-own": "transcript_unreadable"}


def test_nothing_of_the_list_is_shown_or_stored(listed, capsys):
    listed["list"].write_text(_list(_rule(), _rule(NO_FOLDER, NO_FOLDER_DOMAIN)))
    listed["session"]("s-own", listed["fabric"], f"{NAME} {DOMAIN} {NO_FOLDER}")
    analyzer = ConversationAnalyzer(listed["db"])
    analyzer.connect()
    analyzer.run(dry_run=True)
    stats = _run(listed)
    shown = [*capsys.readouterr(), json.dumps(stats.account_counts)]
    listed["list"].write_text(_list(_rule(), _rule(NO_FOLDER, NO_FOLDER_DOMAIN, "maybe")))
    stats = _run(listed)
    row = _by_session(listed["db"])["s-own"]
    shown += [*capsys.readouterr(), json.dumps(stats.account_counts), str(row["deep_deferred_reason"])]
    for secret in (NAME, DOMAIN, FOLDER, NO_FOLDER, NO_FOLDER_DOMAIN):
        assert not [text for text in shown if secret.casefold() in text.casefold()]


def test_dry_run_counts_a_refused_session_of_the_open_path(listed, monkeypatch, capsys):
    monkeypatch.setattr(da_module, "llm_strategy", lambda: "deepseek-harness")
    _open_session(listed, "s-own", texts=(NAME,))
    analyzer = ConversationAnalyzer(listed["db"])
    analyzer.connect()
    stats = analyzer.run(dry_run=True)
    assert stats.account_counts == {"client_refused": 1}
    assert "client_refused: 1" in capsys.readouterr().out


@pytest.mark.parametrize("reason,content", [("refusal_list_unusable", "versie: ["),
                                            ("refusal_list_incomplete", _list(_rule(NO_FOLDER, NO_FOLDER_DOMAIN)))])
def test_a_list_that_cannot_be_trusted_degrades_beacon_and_digest(listed, monkeypatch, digests, reason, content):
    listed["list"].write_text(content)
    listed["session"]("s-client", listed["groups"]["group-b"])
    listed["session"]("s-own", listed["fabric"])
    beacon = _beacon(listed, monkeypatch)
    assert beacon["status"] == "degraded" and beacon["details"]["reason"] == reason
    waiting = 2 if reason == "refusal_list_unusable" else 1
    assert f"## Samenvatting\n- **DEGRADED**: {reason}; sessions waiting for it: {waiting}\n" in digests()


def test_a_run_without_new_sessions_still_writes_the_line(listed, digests):
    listed["list"].write_text("versie: [")
    listed["session"]("s-own", listed["fabric"])
    _run(listed)
    for path in (listed["tmp"] / "base").glob("reports/nightly/*.md"):
        path.unlink()
    conn = sqlite3.connect(listed["db"])
    conn.execute("DELETE FROM nightly_digests")
    conn.commit()
    conn.close()
    _run(listed)
    assert "refusal_list_unusable; sessions waiting for it: 1" in digests()


def test_a_good_list_with_only_a_refused_session_is_ok(listed, monkeypatch, digests):
    listed["session"]("s-no", listed["refused"])
    beacon = _beacon(listed, monkeypatch)
    assert beacon["status"] == "ok" and "reason" not in beacon["details"]
    assert beacon["details"]["account_counts"] == {"client_refused": 1}
    assert "DEGRADED" not in digests()


def test_no_key_leaves_the_boundary_without_a_list(accounts):
    boundary = content_class.load_boundary()
    assert boundary.client_refusal_list is None and not boundary.client_refusal_list_error
