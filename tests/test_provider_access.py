"""ADR-131 O6: the key VNX_PROVIDER_ACCESS, a probe against a script that stands in for the CLI, and its ledger."""
import json, sqlite3, subprocess, sys, time  # noqa: E401
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import config_store_db as cs

KEY, NOW, SECRET = "VNX_PROVIDER_ACCESS", datetime(2030, 1, 8, tzinfo=timezone.utc), "invented" + "-value-7"
A, O, OWN = "anthropic", "openai", '"own_key", "secret_name": "INVENTED_NAME"'
MODEL, BAD, TOKEN = {"anthropic": "sonnet", "openai": "gpt-6-astra"}, "answer_unreadable", "ghp_" + "a1" * 12
CLI = f"""#!{sys.executable}
import json, os, subprocess, sys
here = os.path.dirname(os.path.abspath(__file__))
if sys.argv[1] == "mcp": sys.exit(print("[]"))
json.dump([sys.argv, dict(os.environ), os.listdir("."), sys.stdin.read()], open(here + "/seen", "w"))
out, err, code = json.load(open(here + "/plan"))
if code == "hang":
    child = subprocess.Popen(["/bin/sleep", "60"]); print(child.pid, file=open(here + "/child", "w"), flush=True); child.wait()
print(out); print(err, file=sys.stderr); sys.exit(code)
"""

def said(vendor, text="PINEAPPLE", model="claude-sonnet-5-6", error=False, item="reasoning", note=""):
    rows = [{"type": "assistant", "message": {"model": model}}, {"type": "result", "subtype": "success", "is_error": error, "result": text}, {"type": "system"}]
    if vendor == "openai":
        rows = [{"type": "item.completed", "item": {"type": kind, "text": text, "message": note}} for kind in (item, "agent_message")]
    return "\n".join(map(json.dumps, [*rows, {"type": "turn.completed"}][:3]))  # claude writes a note after its result

@pytest.fixture
def ask(tmp_path, monkeypatch):
    for name in ("claude", "codex"):
        (tmp_path / name).write_text(CLI)
        (tmp_path / name).chmod(0o755)
    for name, value in (("PATH", f"{tmp_path}:/usr/bin:/bin"), ("HOME", str(tmp_path)), ("INVENTED_NAME", SECRET), (KEY, '{"anthropic": {"access": "subscription"}}')):
        monkeypatch.setenv(name, value)
    def run(vendor, out=None, err="", code=0, access='"subscription"', raw=None, model=None, call="probe", now=NOW):
        assert getattr(cs.config_registry.CONFIG_REGISTRY.get(KEY), "requires_approval", False), "no such key with approval"
        import provider_access
        with sqlite3.connect(tmp_path / "runtime_coordination.db") as conn:
            cs.set_config(conn, "p1", KEY, "", actor="t", approval_id="A-1")
            conn.execute("UPDATE project_config SET config_value = ?", (f'{{"{vendor}": {{"access": {access}}}}}' if raw is None else raw,))
        (tmp_path / "plan").write_text(json.dumps([said(vendor) if out is None else out, err, code]))
        return getattr(provider_access, call)(vendor, model or MODEL[vendor], project_id="p1", state_dir=tmp_path, now=now)
    return run

@pytest.mark.parametrize("vendor,head,name", [(A, "-p --output-format stream-json", "ANTHROPIC_API_KEY"), (O, "exec --json --sandbox read-only", "CODEX_API_KEY")])
def test_the_call_is_the_one_of_the_lane_and_the_key_is_in_one_variable(ask, tmp_path, vendor, head, name):
    assert ask(vendor, access=OWN)[:2] == ("answered", None)
    argv, env, files, stdin = json.loads((tmp_path / "seen").read_text())
    assert " ".join(argv[1:]).startswith(head) and (vendor == O or "--tools  --" in " ".join(argv)) and f"--model {MODEL[vendor]} " in " ".join(argv)
    assert files == [] and [k for k, v in env.items() if SECRET in v] == [name] and SECRET not in str(argv) + stdin
    assert json.loads((tmp_path / "provider_probes.ndjson").read_text()) == dict(
        schema="provider_probe/1", ts=NOW.isoformat(), project_id="p1", vendor=vendor, access="own_key", secret_name=OWN.split('"')[-2], reason=None,
        lane=Path(argv[0]).name, model=MODEL[vendor], result="answered")

@pytest.mark.parametrize("vendor,out,err,code,reason", [
    (A, said(A, "no PINEAPPLE"), "", 0, BAD), (A, "", "", 0, BAD), (A, "PINEAPPLE", "", 0, BAD), (O, '{"type": "turn.completed"}', "", 0, BAD),
    (A, None, "", 1, BAD), (A, said(A, error=None), "", 0, BAD), (O, said(O, item="command_execution"), "", 0, BAD),
    (A, said(A, "Credit balance is too low", error=True), "", 1, "credit_empty"), (O, "", "401 Unauthorized", 1, "login_missing"),
    (A, said(A, model="claude-opus-5-5"), "", 0, "model_not_reached"), (A, said(A).split("\n")[1], "", 0, "model_not_reached"),
    (O, said(O, note="model rerouted: x"), "", 0, "model_not_reached"), (A, "", "", "hang", "probe_timeout")])
def test_only_the_word_of_the_right_model_answers(ask, tmp_path, monkeypatch, vendor, out, err, code, reason):
    monkeypatch.setenv("VNX_PROVIDER_PROBE_TIMEOUT_SECONDS", "2" if code == "hang" else "60")
    assert ask(vendor, out, err, code).reason == reason
    assert code != "hang" or any(subprocess.call(f"kill -0 $(cat {tmp_path}/child) 2>/dev/null", shell=True) or time.sleep(0.05) for _ in range(100))

@pytest.mark.parametrize("raw,reason", [("", "not_used"), ('{"anthropic": {"access": "not_used"}}', "not_used"),
    *((raw, "access_unreadable") for raw in ("{", '{"x": {"access": "not_used"}}', '{"anthropic": {"access": "subscription", "x": 1}}',
        '{"anthropic": {"access": "x"}, "anthropic": {"access": "subscription"}}', f'{{"anthropic": {{"access": {OWN}, "x": 1}}}}',
        f'{{"anthropic": {{"access": {OWN[:-14]}{TOKEN}"}}}}')), ('{"anthropic": {"access": "own_key", "secret_name": "a-b"}}', "secret_name_invalid"),
    ('{"anthropic": {"access": "own_key", "secret_name": "NOT_SET"}}', "secret_absent")])
def test_without_usable_access_nothing_starts_whatever_the_environment_says(ask, tmp_path, raw, reason):
    assert ask(A, raw=raw)[:2] == ("refused", reason) and not (tmp_path / "seen").exists()
    if reason == "access_unreadable":
        with sqlite3.connect(tmp_path / "runtime_coordination.db") as conn, pytest.raises(ValueError) as caught:
            cs.set_config(conn, "p1", KEY, raw, actor="t", approval_id="A-1")
        assert (caught.value.code, caught.value.field) == (reason, KEY) and caught.value.__context__ is None

def test_a_refused_route_a_spent_budget_a_missing_cli_and_a_failed_write_never_answer(ask, tmp_path, monkeypatch):
    assert ask(A, model="gpt-6-astra").reason == "model_not_reached" and not (tmp_path / "seen").exists()
    (tmp_path / "claude").unlink()
    assert ask(A).reason == "cli_missing"
    (tmp_path / "provider_probes.ndjson").rename(tmp_path / "old").with_name("provider_probes.ndjson").mkdir()
    assert ask(O).result == "unreadable"
    monkeypatch.setenv("VNX_PAID_LANE_DAILY_BUDGET_USD", "0"), monkeypatch.setattr("paid_lane_budget.is_paid_lane", lambda _: True)
    (tmp_path / "provider_probes.ndjson").rmdir()
    assert ask(O).reason == "credit_empty"

def test_an_unknown_error_is_shown_masked_and_cut_and_never_stored(ask, tmp_path, capfd):
    found = ask(O, "", f"odd {SECRET} {TOKEN} " + "z" * 300, 1, access=OWN)
    shown = str(found) + "".join(capfd.readouterr()) + (tmp_path / "provider_probes.ndjson").read_text()
    assert found.reason == BAD and len(found.detail) == 200 and SECRET not in shown and TOKEN not in shown

@pytest.mark.parametrize("hours,want", [(167, ("answered", None)), (169, ("unreadable", "probe_stale")), (-1, ("unreadable", "answer_unreadable"))])
def test_a_reader_gets_a_probe_of_one_week_at_most(ask, tmp_path, hours, want):
    assert ask(A, call="last_probe") is None and ask(A).result == "answered" and ask(A, call="last_probe", access=OWN) is None
    assert ask(A, access=OWN).result == "answered" and ask(A, call="last_probe", access=OWN.replace("INVENTED", "OTHER")) is None  # another secret
    assert ask(A, call="last_probe", now=NOW + timedelta(hours=hours), access=OWN)[:2] == ask(A, call="last_probe", now=NOW + timedelta(hours=hours))[:2] == want
    ledger = tmp_path / "provider_probes.ndjson"
    for line, reason in ((ledger.read_text().replace('"p1"', '"p2"').replace("2030", "2029"), None), ("{torn\n", BAD)):
        assert ledger.write_text(ledger.read_text() + line) and ask(A, call="last_probe").reason == reason

def _line(model="opus", hours=1, result="answered", **over):
    return json.dumps({"schema": "provider_probe/1", "ts": (NOW - timedelta(hours=hours)).isoformat(), "project_id": "p1", "vendor": A,
        "access": "subscription", "lane": "claude", "model": model, "result": result, "reason": None if result == "answered" else "credit_empty", **over})

# (ledger: lines, None for no file, "folder"; what the probe of "opus" gives). The age limit of the project is 5 hours, not the default.
YES, NO, TORN, OLD = ("answered", None), ("refused", "credit_empty"), ("unreadable", "answer_unreadable"), ("unreadable", "probe_stale")
NAMED = {"secret_name": "FIRST_NAME"}  # the name of a variable, no value
TABLE = {
    "good": ([_line()], YES), "another access": ([_line(access="own_key", **NAMED)], None),
    "another name of the secret": ([_line(**NAMED)], None),
    "torn in front": (["{torn", _line()], YES), "torn after": ([_line(), "{torn"], TORN),
    "blank line after": ([_line(), ""], TORN), "bytes that are no text after": ([_line(), b"\xff".decode("latin-1")], TORN),
    "another schema after": ([_line(), _line(schema="provider_probe/2")], TORN),
    "time in the future": ([_line(), _line(hours=-1)], TORN), "future, then repaired": ([_line(hours=-1), _line()], YES),
    "just below the limit": ([_line(hours=4.99)], YES), "just above the limit": ([_line(hours=5.01)], OLD),
    "newer refusal": ([_line(), _line(result="refused")], NO),
    "the file decides, not the time": ([_line(hours=1), _line(hours=2, result="refused")], NO),
    "answered with a reason": ([_line(reason="credit_empty")], TORN),
    "two names of one model": ([_line(result="refused"), _line("claude-opus-4-8")], YES),
    "another project": ([_line(project_id="p10")], None), "another vendor": ([_line(vendor=O)], None),
    "no file": (None, None), "a folder": ("folder", TORN),
}

@pytest.mark.parametrize("ledger,want", TABLE.values(), ids=TABLE)
def test_the_three_readers_give_one_outcome(tmp_path, monkeypatch, ledger, want):
    import provider_access, readiness, vendor_policy  # noqa: E401
    monkeypatch.delenv("VNX_PROVIDER_PROBE_MAX_AGE_HOURS", raising=False)
    with sqlite3.connect(tmp_path / "runtime_coordination.db") as conn:
        cs.set_config(conn, "p1", KEY, '{"anthropic": {"access": "subscription"}}', actor="t", approval_id="A-1")
        cs.set_config(conn, "p1", "VNX_PROVIDER_PROBE_MAX_AGE_HOURS", "5", actor="t", approval_id="A-1")
    path = tmp_path / "provider_probes.ndjson"
    if ledger == "folder":
        path.mkdir()
    elif ledger is not None:
        path.write_bytes("".join(line + "\n" for line in ledger).encode("latin-1"))
    asked = dict(project_id="p1", state_dir=tmp_path, now=NOW)
    found = provider_access.last_probe(A, "opus", **asked)
    assert (found and found[:2]) == want
    state = want[0] if want in (YES, NO) else "unmeasured"
    assert readiness._answer(tmp_path, "p1", A, "opus", NOW) == readiness._answer(tmp_path, "p1", A, None, NOW) == state
    if want == YES:
        assert [provider_access.model_key(m) for m in vendor_policy.models_reached(A, **asked)] == [provider_access.model_key("opus")]
    else:
        with pytest.raises(vendor_policy.VendorRefused) as caught:
            vendor_policy.models_reached(A, **asked)
        assert caught.value.code == "models_unmeasured"

def test_the_models_stay_in_the_order_first_probed_and_an_unreadable_limit_answers_nothing(tmp_path, monkeypatch):
    import provider_access, readiness, vendor_policy  # noqa: E401
    with sqlite3.connect(tmp_path / "runtime_coordination.db") as conn:
        cs.set_config(conn, "p1", KEY, '{"anthropic": {"access": "subscription"}}', actor="t", approval_id="A-1")
    (tmp_path / "provider_probes.ndjson").write_text("\n".join([_line(), _line("sonnet"), "{torn", _line("sonnet"), _line()]))
    asked = dict(project_id="p1", state_dir=tmp_path, now=NOW)
    assert vendor_policy.models_reached(A, **asked) == ("opus", "sonnet")
    real = provider_access.config_registry.get_for_project
    monkeypatch.setattr(provider_access.config_registry, "get_for_project",
        lambda key, *of: "soon" if key == provider_access.AGE_KEY else real(key, *of))
    assert provider_access.last_probe(A, "opus", **asked)[:2] == OLD and readiness._answer(tmp_path, "p1", A, None, NOW) == "unmeasured"
    with pytest.raises(vendor_policy.VendorRefused) as caught:
        vendor_policy.models_reached(A, **asked)
    assert caught.value.field == provider_access.AGE_KEY
