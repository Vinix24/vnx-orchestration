"""ADR-131 decisions 7 and 8 (O3 part a): one vendor for a project, and the seats it can give."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone

import pytest

import review_stack_support  # noqa: F401  (puts scripts/ and scripts/lib on sys.path)
import config_store_db as store
import provider_access
import vendor_policy as vp

NOW = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)
SAME_KEY = "VNX_REVIEW_SAME_MODEL_GATES"


def approve(state, project="p1", **rows):
    state.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(state / "runtime_coordination.db")) as conn:
        for key, value in rows.items():
            store.set_config(conn, project, key, value, actor="test", approval_id="B-1")


def probe(state, model, vendor="anthropic", *, age_h=1, project="p1", **over):
    row = {"schema": "provider_probe/1", "ts": (NOW - timedelta(hours=age_h)).isoformat(), "project_id": project,
           "vendor": vendor, "access": "subscription", "lane": "cli", "model": model, "result": "answered",
           "reason": None, **over}
    state.mkdir(parents=True, exist_ok=True)
    with (state / provider_access.LEDGER).open("a", encoding="utf-8") as ledger:
        ledger.write(json.dumps(row) + "\n")


def refused(call, *args, **kwargs):
    with pytest.raises(vp.VendorRefused) as caught:
        call(*args, **kwargs)
    return caught.value.code


def reached(state, access='{"anthropic": {"access": "subscription"}}', **rows):
    approve(state, VNX_PROVIDER_ACCESS=access, **rows)
    return vp.models_reached("anthropic", project_id="p1", state_dir=state, now=NOW)


def test_no_database_no_row_another_project_and_the_environment_are_multi(tmp_path, monkeypatch):
    monkeypatch.setenv("VNX_VENDORS", "single")
    monkeypatch.setenv("VNX_OVERRIDE_VENDORS", "single")
    assert vp.read("p1", tmp_path) == vp.VendorPolicy("multi", None)
    approve(tmp_path, project="p10", VNX_VENDORS="single", VNX_SINGLE_VENDOR="openai")
    assert vp.read("p1", tmp_path) == vp.VendorPolicy("multi", None)
    assert vp.read("p10", tmp_path).vendor == "openai"


@pytest.mark.parametrize("vendor", ["anthropic", "openai"])
def test_every_allowed_value_is_read(tmp_path, vendor):
    approve(tmp_path, VNX_VENDORS="single")
    assert refused(vp.read, "p1", tmp_path) == "vendor_unnamed"
    approve(tmp_path, VNX_SINGLE_VENDOR=vendor)
    assert vp.read("p1", tmp_path) == vp.VendorPolicy("single", vendor)
    approve(tmp_path, VNX_VENDORS="multi")
    assert vp.read("p1", tmp_path) == vp.VendorPolicy("multi", None)


@pytest.mark.parametrize("key, change, code", [
    ("VNX_VENDORS", "approval_id = NULL", "vendors_unreadable"), ("VNX_VENDORS", "approval_id = ' '", "vendors_unreadable"),
    ("VNX_VENDORS", "config_value = 'Single'", "vendors_unreadable"), ("VNX_VENDORS", "config_value = ''", "vendors_unreadable"),
    ("VNX_SINGLE_VENDOR", "approval_id = NULL", "vendors_unreadable"), (SAME_KEY, "approval_id = NULL", "vendors_unreadable"),
    ("VNX_SINGLE_VENDOR", "config_value = 'moonshot'", "vendors_unreadable"), ("VNX_SINGLE_VENDOR", "config_value = ''", "vendor_unnamed"),
])
def test_a_row_that_cannot_be_read_refuses(tmp_path, key, change, code):
    approve(tmp_path, VNX_VENDORS="single", VNX_SINGLE_VENDOR="openai", **{SAME_KEY: "codex_gate"})
    with closing(sqlite3.connect(tmp_path / "runtime_coordination.db")) as conn, conn:
        conn.execute(f"UPDATE project_config SET {change} WHERE config_key = ?", (key,))
    assert refused(vp.require_vendor, "codex", project_id="p1", state_dir=tmp_path) == code


def test_a_broken_database_refuses(tmp_path):
    (tmp_path / "runtime_coordination.db").write_bytes(b"not a database" * 100)
    assert refused(vp.read, "p1", tmp_path) == "vendors_unreadable"


@pytest.mark.parametrize("identifier, code", [
    ("opus", None), ("sonnet-5-6", None), ("claude", None), ("gpt-6-astra", "vendor_not_configured"),
    ("deepseek-v4-pro", "vendor_not_configured"), ("kimi-k3", "vendor_not_configured"),
    ("glm-5.2", "vendor_not_configured"), ("gemini-2.5-pro", "vendor_not_configured"),
    ("gemma-4b-local", "vendor_unknown"), ("nobody-1", "vendor_unknown"), ("", "vendor_unknown"), (None, "vendor_unknown"),
])
def test_require_vendor(tmp_path, identifier, code):
    vp.require_vendor(identifier, project_id="p1", state_dir=tmp_path)
    approve(tmp_path, VNX_VENDORS="single", VNX_SINGLE_VENDOR="anthropic")
    if code:
        assert refused(vp.require_vendor, identifier, project_id="p1", state_dir=tmp_path) == code
    else:
        vp.require_vendor(identifier, project_id="p1", state_dir=tmp_path)


def test_models_reached_takes_the_last_answer_per_model(tmp_path):
    assert refused(reached, tmp_path) == "models_unmeasured"
    probe(tmp_path, "opus", age_h=168)
    probe(tmp_path, "haiku", age_h=169)
    probe(tmp_path, "sonnet", age_h=3)
    probe(tmp_path, "sonnet", age_h=1, result="refused")  # an older line of the file, between two that answered
    probe(tmp_path, "sonnet", age_h=2)
    probe(tmp_path, "fable-5", project="p10")
    probe(tmp_path, "gpt-6-astra", vendor="openai")
    assert reached(tmp_path) == ("opus", "sonnet")  # the order in the file decides, not the time
    probe(tmp_path, "opus", schema="provider_probe/2")  # one bad line: the whole ledger is unmeasured
    assert refused(reached, tmp_path) == "models_unmeasured"


def test_models_reached_follows_the_key_for_the_age(tmp_path):
    probe(tmp_path, "opus", age_h=5)
    probe(tmp_path, "sonnet", age_h=6)
    assert reached(tmp_path) == ("opus", "sonnet")
    assert reached(tmp_path, VNX_PROVIDER_PROBE_MAX_AGE_HOURS="5") == ("opus",)
    assert refused(reached, tmp_path, VNX_PROVIDER_PROBE_MAX_AGE_HOURS="4") == "models_unmeasured"
    with closing(sqlite3.connect(tmp_path / "runtime_coordination.db")) as conn, conn:
        conn.execute("UPDATE project_config SET config_value = 'soon' WHERE config_key = 'VNX_PROVIDER_PROBE_MAX_AGE_HOURS'")
    assert refused(reached, tmp_path) == "models_unmeasured"


def test_only_a_probe_over_the_access_of_today_counts(tmp_path):
    def own(name):
        return {"access": "own_key", "secret_name": name}
    probe(tmp_path, "opus")
    probe(tmp_path, "sonnet", **own("FIRST_NAME"))
    assert reached(tmp_path) == ("opus",)
    assert reached(tmp_path, json.dumps({"anthropic": own("FIRST_NAME")})) == ("sonnet",)
    for access in (json.dumps({"anthropic": own("SECOND_NAME")}), '{"anthropic": {"access": "not_used"}}', "{}"):
        assert refused(reached, tmp_path, access) == "models_unmeasured"
    with closing(sqlite3.connect(tmp_path / "runtime_coordination.db")) as conn, conn:
        conn.execute("UPDATE project_config SET approval_id = NULL")
    assert refused(vp.models_reached, "anthropic", project_id="p1", state_dir=tmp_path, now=NOW) == "models_unmeasured"


@pytest.mark.parametrize("over", [{"age_h": 169}, {"age_h": -1}, {"result": "refused"}, {"result": None}, {"result": "ok"},
                                  {"ts": None}, {"ts": "2026-12-31T11:00:00"}, {"model": ""}, {"schema": "provider_probe/2"}])
def test_a_probe_that_proves_nothing_is_never_an_empty_list(tmp_path, over):
    probe(tmp_path, **{"model": "opus", **over})
    assert refused(reached, tmp_path) == "models_unmeasured"
    (tmp_path / provider_access.LEDGER).write_bytes(b'{"schema": "prov')  # a torn line
    assert refused(reached, tmp_path) == "models_unmeasured"


@pytest.mark.parametrize("models, builder, gates, expected", [
    (["opus", "sonnet"], None, "", ("opus", "sonnet", "other_model")),
    (["opus", "sonnet"], "opus", "claude_gate", ("sonnet", "opus", "same_model")),
    (["opus", "sonnet"], "claude-sonnet-5-6", "", ("opus", None, None)),
    (["opus", "sonnet", "haiku"], "opus", "", ("sonnet", "haiku", "other_model")),
    (["opus"], None, "", ("opus", None, None)),
    (["opus", "claude-opus-4-8", "opus-unplaced"], None, "codex_gate", ("opus", None, None)),
    (["opus"], None, "claude_gate", ("opus", "opus", "same_model")),
    (["opus"], "opus", "", "same_model_not_allowed"), (["opus", "sonnet"], "nobody-1", "claude_gate", "same_model_not_allowed"),
    (["opus-unplaced"], None, "", "models_unmeasured"), ([], None, "claude_gate", "models_unmeasured"),
    (["opus", "gpt-6-astra"], None, "", "vendor_not_configured")])
def test_seats(tmp_path, models, builder, gates, expected):
    approve(tmp_path, VNX_VENDORS="single", VNX_SINGLE_VENDOR="anthropic", **{SAME_KEY: gates})
    policy = vp.read("p1", tmp_path)
    if isinstance(expected, str):
        assert refused(vp.seats, policy, models, builder_model=builder) == expected
        return
    got = vp.seats(policy, models, builder_model=builder)
    assert (got.first, got.second, got.second_is) == expected
    assert got.reason == (None if got.second else "same_model_not_allowed")
