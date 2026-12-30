"""A client domain in a review text refuses an outside reviewer (ADR-117 decision 3, OI-3794 part 1). Every name is invented."""
import hashlib, json, os, sys
from unittest import mock

import pytest

from test_review_content_check import ask, bound, dispatch, gate, panel, starts, world  # noqa: F401  two fixtures and their helpers

import plan_gate_panel, provider_switch

CLIENT, OWN, PRINTED = "acme-shop.example", "our-tool.example", "quiet.example"
PRINT = hashlib.md5(PRINTED.encode(), usedforsecurity=False).hexdigest()[:12]
FOUND, UNUSABLE = "source=client_domain_in_text", "source=client_name_list_unusable"
LIST = {"clients": [{"name": "Acme Shop", "domains": [CLIENT, OWN]}, {"name": "Loose", "domains": []}],
        "domain_fingerprints": [PRINT], "other": 1}

def path_shown(world, caplog, *shown):
    """Another module's log line may name the temporary directory; what was said or printed and our own log lines may not."""
    ours = ("client_name_check", "content_class", "review_content_check")
    logged = [caplog.handler.format(record) for record in caplog.records if record.module in ours]
    return str(world).lower() in " ".join([*shown, *logged]).lower()

@pytest.fixture
def listed(world):
    def write(text=None, **changes):
        (world / "names.yaml").write_text(json.dumps({**LIST, **changes}) if text is None else text)
        (world / "own.yaml").write_text(json.dumps({"own_domains": [OWN]}))
        bound(world, client_name_lists=[str(world / "names.yaml"), "~/own.yaml"])
    write()
    return write

@pytest.mark.parametrize("text, places", [
    (f"+ see {CLIENT} here", 1), (CLIENT, 1), (f"-{CLIENT}\n+www.{CLIENT}/a", 2), (f"mail x@{CLIENT}.", 1), (f"https://{CLIENT}:8/a?b", 1),
    (CLIENT.upper(), 1), (f"_{CLIENT}_", 1), (f"a..{CLIENT}-", 1), (f"u=https%3A%2F%2F{CLIENT}", 1), (f'"a\\n{CLIENT}\\u003c"', 1),
    (f"at {PRINTED} and shop.{PRINTED.upper()}", 2), (f"{OWN} {CLIENT}", 1),
    (f"{CLIENT}.other.net", 0), (f"my{CLIENT} my-{CLIENT} {CLIENT}s", 0), (f"{OWN} www.{OWN} a@{OWN}", 0), ("the Acme Shop, acme-shop", 0), ("", 0)])
def test_the_places_of_a_client_domain(world, listed, capsys, caplog, text, places):
    for kind in ("diff", None):
        said = ask(world, text=text, kind=kind)
        assert said is None if not places else said.endswith(f"class=client provider=codex project=tool {FOUND}: places={places}"), said
        assert ask(world, "claude", text=text, kind=kind) is None and ask(world, "litellm:ollama/x", text=text, kind=kind) is None
    printed = "".join(capsys.readouterr())
    shown = f"{said} {caplog.text} {printed}".lower()
    assert not any(leak in shown for leak in ("example", "acme", "quiet", PRINT, "yaml")) and not path_shown(world, caplog, str(said), printed)

def test_without_the_key_nothing_is_checked_and_one_notice_says_so(world, monkeypatch, capsys):
    if module := sys.modules.get("client_name_check"):
        monkeypatch.setattr(module, "_absent_notice_given", False)
    assert [ask(world, text=CLIENT, kind="diff") for _ in range(2)] == [None, None]
    assert capsys.readouterr().err.count("client_name_lists is not configured") == 1

@pytest.mark.parametrize("key", [None, 1, [], "~/names.yaml", ["names.yaml"], ["~/names.yaml", 1], ["~/names.yaml", "~/gone.yaml"], ["~"], ["~/a\0b"]])
def test_a_key_that_cannot_be_used_refuses(world, listed, key):
    bound(world, client_name_lists=key)
    said = ask(world, text="clean", kind="diff")
    assert UNUSABLE in said and "the operator repairs it" in said and "yaml" not in said and str(world) not in said
    assert ask(world, "claude", text="clean") is None

@pytest.mark.parametrize("text", [
    "", "- a", "{", "a: b: acme", "other: 1", "{clients: [], domain_fingerprints: [], own_domains: []}", "clients:", "clients: {}", "clients: [acme]",
    "clients: [{name: acme}]", "clients: [{domains: acme.example}]", "clients: [{domains: [1]}]", "clients: [{domains: [acme]}]", "clients: [{domains: ['']}]",
    "clients: [{domains: ['https://acme.example']}]", "clients: [{domains: ['*.acme.example']}]", "clients: [{domains: [a.example], domains: []}]",
    "domain_fingerprints:", "domain_fingerprints: [123456789012]", "domain_fingerprints: [1234567.0123]", "domain_fingerprints: [0a1b]",
    "domain_fingerprints: [0a1b2c3d4e5g]", "domain_fingerprints: 0a1b2c3d4e5f", "own_domains:", "own_domains: [acme]", "own_domains: acme.example", "a: \0"])
def test_a_list_that_cannot_be_used_refuses(world, listed, caplog, capsys, text):
    listed(text)
    said = ask(world, text="clean", kind="diff")
    assert f"{UNUSABLE}: a list of client_name_lists cannot be used (file 1: " in said and "the operator repairs it" in said
    printed = capsys.readouterr().err
    assert not any(leak in said + caplog.text + printed for leak in ("acme", "1234", "0a1b")) and not path_shown(world, caplog, said, printed)

def test_bytes_that_are_no_text_refuse_and_the_error_keeps_no_context(world, listed):
    (world / "names.yaml").write_bytes(b"\xff\xfe")
    assert "(file 1: UnicodeDecodeError)" in ask(world, text="clean")
    from client_name_check import NameListUnusable, load_names
    with pytest.raises(NameListUnusable) as said:
        load_names([world / "names.yaml"])
    assert said.value.__context__ is None and said.value.__cause__ is None

def test_the_next_start_sees_a_changed_list(world, listed):
    listed(clients=[], domain_fingerprints=[PRINT])
    assert ask(world, text=CLIENT, kind="diff") is None
    listed()
    assert FOUND in ask(world, text=CLIENT, kind="diff")

def test_the_canary_still_refuses_in_a_diff(world, listed):
    assert "source=canary" in ask(world, text=(world / "token").read_text(), kind="diff")

def test_a_text_of_two_megabytes(world, listed):
    prints = [hashlib.md5(f"p{n}.example".encode(), usedforsecurity=False).hexdigest()[:12] for n in range(200)]
    listed(clients=[{"domains": [f"c{n}.example" for n in range(40)]}], domain_fingerprints=prints)
    lines = "".join(f"+    value_{n} = module.attr{n}.call(x{n})  # %d\n" for n in range(25000))
    text = lines + "a" * 500_000 + " " + "b." * 250_000 + f"\n{lines[:9000]} www.c7.example p199.example"
    assert len(text) > 2_000_000 and ask(world, text=text, kind="diff").endswith("places=2")

def test_every_route_refuses_before_a_start(world, starts, listed, monkeypatch, capsys):
    text = f"+ https://www.{CLIENT}/x"
    for name in ("codex_gate", "gemini_review", "deepseek_gate"):
        result, on_disk = gate(world, name, text)
        assert (result["status"], result["reason"]) == ("not_executable", "content_class_provider") and FOUND in on_disk.read_text(), name
    assert [dispatch("deepseek-harness", text, role) for role in ("backend-developer", "review-gate")] == [4, 4]
    assert FOUND in panel(world, text)["panelists"][0]["error"] and starts == []
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://api.deepseek.com/anthropic")  # a Claude seat that is redirected
    with pytest.raises(RuntimeError, match=FOUND):
        plan_gate_panel._content_checked_checkout("d-1", "opus", text, world / "data", world / "real/b")
    assert CLIENT not in capsys.readouterr().err

def test_the_review_after_a_build_passes_the_check(world, starts, listed, monkeypatch):
    """The obligation runner builds this manager, and its ``request_and_execute`` runs every requested seat in ``execute_gate``."""
    import gate_obligation_runner
    payload = {"gate": "codex_gate", "status": "requested", "branch": "feat/x", "pr_number": 7, "commit_sha": "e" * 40, "prompt": CLIENT}
    with mock.patch.dict(os.environ):  # the manager fills in every path variable that is not set
        manager = gate_obligation_runner._build_manager(world / "data/state")
        monkeypatch.setattr(manager, "_load_request_payload", lambda *a: payload)
        result = manager.execute_gate(gate="codex_gate", pr_number=7)
    assert result["reason"] == "content_class_provider" and FOUND in json.dumps(result) and starts == []
