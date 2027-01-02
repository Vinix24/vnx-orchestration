"""The step ``providers`` of ``vnx setup`` (ADR-131, O8 part c): real rows, real probes, and a script as the CLI of a vendor."""
import contextlib
import json
import sqlite3
from datetime import timedelta
from types import SimpleNamespace

import pytest

import config_store_db as cs
from test_setup_engine import E, Killed, NOW, SECRET, shop  # noqa: F401
from test_setup_status import CLI

KEY, SUB, LONG = "VNX_PROVIDER_ACCESS", "subscription", "A1" * 20  # 40 signs in the form of a name: no name of a variable
ROWS = tuple(row for row in E._ROW if row.id == "providers") if E else ()
SEATS = ["sonnet", "gpt-6-astra", "opus"]  # the builder, then the seats of the plan-gate and of the review stack


@pytest.fixture
def town(shop, tmp_path, monkeypatch):  # noqa: F811
    """A project after ``init``, and the row of this one step. The stages have their own tests and take seconds."""
    (cli := tmp_path / "cli").mkdir(), monkeypatch.setenv("PATH", f"{cli}:/usr/bin:/bin")
    for name in "claude", "codex":
        (cli / name).write_text(CLI), (cli / name).chmod(0o755)
    monkeypatch.setattr(E, "_measure", lambda *_: tuple(E.readiness.Stage(name, "reached", ()) for name in E.readiness.STAGE_CHECKS))
    monkeypatch.setattr(E, "_ROW", ()), shop.run()
    monkeypatch.setattr(E, "_ROW", ROWS)
    state, db = shop.data / "state", shop.data / "state/runtime_coordination.db"

    def go(**answers):
        end = shop.run(**answers)
        return end if isinstance(end, str) else end.open_steps[0].reason if end.open_steps else shop.states().get("providers")

    def sql(text, *values):
        with contextlib.closing(sqlite3.connect(db)) as conn, conn:
            cs.ensure_config_tables(conn)
            return conn.execute(text, values).fetchall()

    def stand(key, value, approval="A-1"):
        sql("INSERT INTO project_config VALUES ('my-shop', ?, ?, 'string', 't', 't', ?)", key, value, approval)

    def kept():
        return b"".join(path.read_bytes() for path in shop.data.rglob("*") if path.is_file()).decode("latin-1") + "\n".join(shop.said)
    return SimpleNamespace(
        go=go, sql=sql, stand=stand, kept=kept, cli=cli, state=state, db=db, said=shop.said, states=shop.states, run=shop.run,
        rows=lambda: dict(sql("SELECT config_key, config_value FROM project_config")),
        calls=lambda: (cli / "calls").read_text().split() if (cli / "calls").exists() else [])


@pytest.mark.parametrize("claude, codex, end, calls", [
    (SUB, SUB, "done", SEATS), (SUB, "not_used", "done", ["sonnet", "opus"]),
    ("own_key:INVENTED_NAME", "not_used", "done", ["sonnet", "opus"]), ("own_key:NOT_SET", "not_used", "secret_absent", []),
    ("not_used", SUB, "not_used", ["gpt-6-astra"])])  # the builder is claude: without it the step is not done
def test_an_answer_is_the_approval_and_a_second_run_writes_and_calls_nothing(town, monkeypatch, claude, codex, end, calls):
    monkeypatch.setenv("INVENTED_NAME", "invented-value-7")
    assert town.go(anthropic=claude, openai=codex) == end and town.calls() == calls
    want = {"access": claude.partition(":")[0], **({"secret_name": claude.partition(":")[2]} if ":" in claude else {})}
    assert json.loads(town.rows()[KEY]) == {"anthropic": want, "openai": {"access": codex}}
    run_id = E.setup_steps.read_rows(town.state, "my-shop")[-1].run_id
    audit = [(KEY, f"setup:{run_id}", "answered in vnx setup (terminal)")]
    assert town.sql("SELECT config_key, approval_id, reason FROM project_config_audit") == audit
    assert "deepseek/deepseek-v4-pro: no probe, this vendor is not used. Its seat in 'review' stays open." in town.said
    assert "invented-value-7" not in town.kept()
    if end == "done":
        assert town.go() == town.go(anthropic=SUB, openai=SUB) == "done" and town.calls() == calls
        assert len(town.sql("SELECT 1 FROM project_config_audit")) == 1


def test_a_wrong_answer_is_refused_and_leaves_nothing(town):
    for wrong in (None, "", " ", "x", "Subscription", "own_key", "own_key:", "own_key:a-b", "own_key:A\n", "own_key:A:B", f"{SUB}:X",
                  SECRET, f"own_key:{SECRET}", f"own_key:{LONG}", "own_key:AKIA" + "Q7" * 8):
        assert town.go(anthropic=wrong, openai=SUB) == "answer_missing:providers.anthropic", wrong
        assert town.go(anthropic=SUB, openai=wrong) == "answer_missing:providers.openai", wrong
    assert town.rows() == {} and town.sql("SELECT 1 FROM project_config_audit") == [] and town.calls() == [] and town.states() == {}
    assert not any(text in town.kept() for text in (SECRET, LONG, "Q7Q7"))


def test_a_probe_that_fails_is_named_without_its_text_and_an_answer_is_not_asked_twice(town):
    (town.cli / "error").write_text(f"not logged in {SECRET} odd-words")
    assert town.go(anthropic=SUB, openai="not_used") == "login_missing" and "anthropic/opus: login_missing" in town.said
    assert town.calls() == ["sonnet", "opus"] and SECRET not in town.kept() and "odd-words" not in town.kept()
    (town.cli / "error").unlink()
    E.settings.provider_access.probe("anthropic", "sonnet", project_id="my-shop", state_dir=town.state, now=NOW)
    assert town.go() == "done" and town.calls() == ["sonnet", "opus", "sonnet", "opus"]  # the second run asked opus alone


def test_an_old_answer_counts_no_more_and_is_asked_again(town):
    assert town.go(anthropic=SUB, openai="not_used") == "done"
    ledger = town.state / "provider_probes.ndjson"
    ledger.write_text(ledger.read_text().replace(NOW.isoformat(), (NOW - timedelta(hours=169)).isoformat()))
    assert town.go() == "done" and len(town.calls()) == 4
    assert "gone or changed (probe_stale)" in "".join(town.said)


@pytest.mark.parametrize("value, approval, end, shown", [
    ('{"anthropic": {"access": "subscription"}}', "A-1", "done", '{"anthropic": {"access": "subscription"}}'),
    ("", "A-1", "not_used", "empty"), ('{"anthropic": {"access": "subscription"}}', None, "access_unreadable", "{"),
    ('{"' + SECRET, "A-1", "access_unreadable", "a value that is not valid"), ("odd-words", "A-1", "access_unreadable", "a value that is not valid")])
def test_a_row_that_stands_is_shown_and_stays(town, value, approval, end, shown):
    town.stand(KEY, value, approval)
    assert E.questions(town.cli.parent / "my shop", {}) == () and town.go(anthropic="not_used", openai=SUB) == end
    assert town.rows() == {KEY: value} and town.sql("SELECT 1 FROM project_config_audit") == []
    assert f"{KEY} stands already and stays: {shown}" in (said := "\n".join(town.said)) and SECRET not in said and "odd-words" not in said
    assert town.calls() == (["sonnet", "opus"] if end == "done" else [])  # by the row, not by the answer


def test_with_one_vendor_only_its_seats_are_asked_and_none_at_all_is_not_done(town):
    town.stand("VNX_VENDORS", "single"), town.stand("VNX_SINGLE_VENDOR", "openai")
    assert town.go(anthropic=SUB, openai="not_used") == "not_used" and town.calls() == []
    town.sql("UPDATE project_config SET config_value = 'anthropic' WHERE config_key = 'VNX_SINGLE_VENDOR'")
    assert town.go() == "done" and town.calls() == ["sonnet", "opus"]


def test_killed_after_the_row_the_next_run_goes_on_without_a_question(town, monkeypatch):
    def dies(*_, **__):
        raise Killed
    with monkeypatch.context() as patch, pytest.raises(Killed):
        patch.setattr(E.settings.provider_access, "probe", dies)
        town.go(anthropic=SUB, openai=SUB)
    assert list(town.rows()) == [KEY] and town.go() == "done" and town.calls() == SEATS
    assert len(town.sql("SELECT 1 FROM project_config_audit")) == 1


def test_a_store_that_cannot_be_read_is_not_an_empty_one(town):
    town.db.write_bytes(b"this is no database, " * 99)
    assert town.go(anthropic=SUB, openai=SUB) == f"store_unreadable:{KEY}" and town.calls() == []
