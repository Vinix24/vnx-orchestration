"""review_calibration_run run-set and the call boundary: claim, reserve, call, record."""
from __future__ import annotations

import os
import threading
from types import SimpleNamespace

import pytest

from test_harness_probe_budget import _book, _open_gate
from test_review_calibration_run import answer, args, env, make_set, rcr, rcs, records  # noqa: F401

import cost_ledger  # noqa: E402
import paid_lane_budget as plb  # noqa: E402
from provider_spawns import deepseek_harness_spawn as harness  # noqa: E402

USAGE = {"input_tokens": 1000, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 100}


def run_set(env, *extra, seat="stub"):
    one = args(env, {"answer": answer([], verdict="pass")}, seat=seat)
    shared = one[one.index("--root"):]
    return rcr.main(["run-set", "--seat", seat, "--repeats", "2", *shared, *extra])


def claims(state):
    return sorted(p.name for p in (state / "review_calibration" / "claims").glob("[!.]*"))


@pytest.fixture
def paid(env, monkeypatch):
    """A project store with an open measurement gate and a spawn that answers without a provider."""
    make_set(env[1], "b = 2")
    (env[0] / ".vnx-project-id").write_text("vnx-dev\n")
    monkeypatch.setenv(plb.ENV_DAILY_BUDGET, "10")
    monkeypatch.delenv(plb.ENV_OVERRIDE, raising=False)
    _open_gate(env[2])
    calls = []
    reply = dict(returncode=0, timed_out=False, spawn_refused=None, model="deepseek-flash", **{"token_usage": USAGE},
                 completion={"subtype": "success", "is_error": False, "text": answer([], verdict="pass")})

    def spawn(prompt, model, dispatch_id, terminal_id, **kw):
        calls.append(dict(kw, model=model, spent=plb.spent_today_usd(env[2]), claims=claims(env[2]),
                          parent_data=os.environ["VNX_DATA_DIR"]))
        return SimpleNamespace(**reply)

    monkeypatch.setattr(harness, "spawn_deepseek_harness", spawn)
    return calls, reply


def test_run_one_on_a_real_seat_claims_reserves_then_calls_and_settles(env, paid):
    calls, _ = paid
    assert rcr.main(args(env, {}, seat="deepseek-flash")) == 0
    (call,) = calls
    assert len(call["claims"]) == 1 and call["spent"] == 1.0 and call["role"] == "review-gate"
    assert call["extra_env"]["VNX_DATA_DIR"] == call["parent_data"] != str(env[2].parent)
    assert os.environ["VNX_DATA_DIR"] == str(env[2].parent)
    (rec,) = records(env[2])
    assert rec["claim"] in plb.cost_ledger_path(env[2]).read_text()
    assert rec["outcome"] == "completed" and 0 < plb.spent_today_usd(env[2]) < 0.01
    assert rcr.main(args(env, {}, seat="deepseek-flash")) == 1 and len(calls) == 1


@pytest.mark.parametrize("change", [{"timed_out": True}, {"returncode": 1}, {"token_usage": None},
                                    {"completion": {}},
                                    {"token_usage": {"input_tokens": 5, "output_tokens": 5}},
                                    {"token_usage": {**USAGE, "input_tokens": 0}},
                                    {"token_usage": {**USAGE, "cache_read_input_tokens": -1}}])
def test_a_reservation_without_a_measured_cost_counts_at_its_maximum(env, paid, change):
    paid[1].update(change)
    assert rcr.main(args(env, {}, seat="deepseek-flash")) == 0
    assert plb.spent_today_usd(env[2]) == 1.0


def test_budget_refusal_one_dollar_below_the_ceiling_leaves_the_item_pending(env, paid, capsys):
    _book(env[2], "today", days_ago=0, cost=8.5)
    assert run_set(env, seat="deepseek-flash") == 0
    assert paid[0] == [] and claims(env[2]) == []
    (rec,) = records(env[2])  # the seat stops after its first refusal
    assert (rec["outcome"], rec["reason"]) == ("budget_refused", "budget_exceeded")
    assert "pending=2 claimed=0 done=0 held_unknown=0" in capsys.readouterr().out
    assert plb.spent_today_usd(env[2]) == 8.5


def test_a_spawn_that_never_started_releases_the_claim_and_the_reservation(env, paid, capsys):
    paid[1].update(spawn_refused="local_key_missing", returncode=1)
    assert rcr.main(args(env, {}, seat="deepseek-flash")) == 1
    assert "seat_spawn_refused" in capsys.readouterr().err
    assert claims(env[2]) == [] and records(env[2]) == [] and plb.spent_today_usd(env[2]) == 0


def test_a_paid_seat_takes_no_other_state_dir_and_no_failed_reservation_calls(env, paid, monkeypatch, capsys):
    argv = args(env, {}, seat="deepseek-flash")
    argv[argv.index("--state-dir") + 1] = str(env[0] / "elsewhere" / "state")
    assert rcr.main(argv) == 1 and "state_dir_not_the_projects" in capsys.readouterr().err

    def broken(*a, **k):
        raise OSError("disk")

    monkeypatch.setattr(cost_ledger, "reserve_run", broken)
    assert rcr.main(args(env, {}, seat="deepseek-flash")) == 2
    assert paid[0] == [] and claims(env[2]) == []


def test_overlapping_runs_make_each_call_once(env, monkeypatch, capsys):
    make_set(env[1], "b = 2")
    inside, go, calls = threading.Event(), threading.Event(), []

    def seat(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            inside.set()
            assert go.wait(30)
        return {"answer": answer([], verdict="pass")}

    monkeypatch.setattr(rcr, "call_seat", seat)
    first = threading.Thread(target=run_set, args=(env,))
    first.start()
    assert inside.wait(30)
    assert run_set(env) == 0  # takes the other repeat only
    assert "claimed=1 done=1" in capsys.readouterr().out
    go.set()
    first.join(30)
    assert run_set(env) == 0
    assert len(calls) == 2 and len({r["claim"] for r in records(env[2])}) == 2


def test_interrupted_call_is_held_until_released_with_a_reason(env, monkeypatch, capsys):
    make_set(env[1], "b = 2")
    calls = []

    def die(*a, **k):
        calls.append(1)
        raise KeyboardInterrupt

    monkeypatch.setattr(rcr, "call_seat", die)
    with pytest.raises(KeyboardInterrupt):
        run_set(env)
    (held,) = claims(env[2])
    monkeypatch.setattr(rcr, "call_seat", lambda *a, **k: calls.append(1) or {"error": "provider_error"})
    capsys.readouterr()
    assert run_set(env) == 0 and len(calls) == 2  # only the item without a claim
    assert "pending=0 claimed=0 done=1 held_unknown=1 failed=1" in capsys.readouterr().out
    release = ["run-set", "--state-dir", str(env[2]), "--release"]
    done = next(name for name in claims(env[2]) if name != held)
    for refused in ([done, "--reason", "x"], [held], ["../x", "--reason", "x"], ["absent", "--reason", "x"]):
        assert rcr.main(release + refused) == 1
    assert rcr.main(release + [held, "--reason", "provider shows no charge"]) == 0
    assert records(env[2])[-1]["reason"] == "provider shows no charge" and records(env[2])[-1]["claim"] == held
    assert run_set(env) == 0 and len(calls) == 3


@pytest.mark.parametrize("content", ["", "{broken", "[]", '{"result_id": null}', '{"result_id": ""}'])
def test_a_claim_without_a_readable_result_is_held_and_never_replayed(env, monkeypatch, capsys, content):
    make_set(env[1], "b = 2")
    assert run_set(env) == 0
    (env[2] / "review_calibration" / "claims" / claims(env[2])[0]).write_text(content)
    monkeypatch.setattr(rcr, "call_seat", lambda *a, **k: pytest.fail("replayed"))
    capsys.readouterr()
    assert run_set(env) == 0 and "done=1 held_unknown=1" in capsys.readouterr().out


def test_quota_refusal_releases_the_claim(env, monkeypatch):
    make_set(env[1], "b = 2")
    monkeypatch.setattr(rcr, "call_seat", lambda *a, **k: {"error": "quota_refused"})
    assert run_set(env) == 0
    assert claims(env[2]) == [] and [r["outcome"] for r in records(env[2])] == ["quota_refused"]


def test_lock_drift_refuses_before_any_claim(env, capsys):
    make_set(env[1], "b = 2")
    cases = env[1] / rcs.SET_DIR / "v1" / "cases.json"
    cases.write_text(cases.read_text().replace('"pr": 1', '"pr": 2'))
    assert run_set(env) == 1 and "set_drift" in capsys.readouterr().err
    assert not (env[2] / "review_calibration").exists()
