"""A run of the probe (ADR-118 decision 11): one line, its day, its row and until when it opens. Ids are invented."""
import json
import traceback
from datetime import date, datetime, timedelta, timezone

import pytest
from test_action_offer import PAIR, TOKEN, P, ac, al, r
from test_action_offer import box as offers, home  # noqa: F401  its register, boundary file and pair
from test_action_probe import Probed, action_accounts, turn
from test_action_probe_ledger import FAILED, FULL, PARTIAL, PARTLY, PASSED, WRONG, raw

import action_probe

A, B, BAD = "mailbox-a", "mailbox-b", "observed_invalid"
SIX = datetime(2027, 1, 14, 6, tzinfo=timezone.utc)
KIND = {"p": [PASSED], "f": [FAILED], "a": [PARTIAL], "x": [FAILED, PASSED], "b": [PASSED, PARTIAL], ".": []}
stamp = lambda when: when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731


def told(got=A, at=SIX, **change):
    row = {"account_ref": A, "observed_account": got, "observed_at": stamp(at), "error": None, **change}
    return {"probe_form": "vnx-probe/1", "accounts": [row]}


class Runs(Probed):
    def __init__(self, folder):
        super().__init__(folder)
        self.bound(client_account_rules=[{**PAIR, "accounts": [A]}])

    def held(self, days, today=SIX):
        """Runs at six o'clock on the days before ``today``; the last letter is yesterday."""
        lines = [(line, today.date() - timedelta(days=back)) for back, kind in zip(range(len(days), 0, -1), days) for line in KIND[kind]]
        self.probe.write_bytes(b"".join(raw({**line, "seq": seq, "day": str(day), **dict.fromkeys(
            ("ts", "started_at"), f"{day}T06:00:00Z")}) for seq, (line, day) in enumerate(lines, 1)))

    def run(self, observed, when=SIX, trigger="timer"):
        """The answer; it is what the ledger holds, and it says of the claims what ``claim`` would find."""
        got = action_probe.run(observed, project_id=P, project_root=self.home / "tool", state_dir=self.state, trigger=trigger, now=when)
        line = json.loads(self.probe.read_bytes().splitlines()[-1])
        assert got == {name: line[name] for name in got} and {*got} == {*FULL} - {"contract", "ok"}
        good = action_probe.newest_good(self.state, P, when, 36)
        assert got["good_until"] == (good and stamp(good + timedelta(hours=36))) and not self.ledger.exists()
        return got

    def no(self, code, observed, **given):
        before = self.probe.read_bytes() if self.probe.exists() else None
        with pytest.raises(ac.ActionRefused) as caught:
            self.run(observed, **given)
        shown = "".join(traceback.format_exception(caught.value)) + (before or b"").decode()
        assert caught.value.code == code and ac.exit_code(code) in (2, 78) and TOKEN not in shown and "@" not in str(caught.value)
        assert (self.probe.read_bytes() if self.probe.exists() else None) == before


box = pytest.fixture(lambda offers: Runs(offers.home))


@pytest.mark.parametrize("observed, want", [(told(), {}), (None, PARTLY), (told(B), WRONG)])
def test_the_three_answers_of_the_adr(box, observed, want):
    box.held("p" * 13)
    got = box.run(observed)
    assert al._FIELDS["probe_result"]["run_id"](got["run_id"]) and got["run_id"] != FULL["run_id"]
    want = {name: value for name, value in {**FULL, **want, "run_id": got["run_id"]}.items() if name not in ("contract", "ok")}
    assert json.dumps(got) == json.dumps(want)


def test_a_good_second_run_opens_the_claims_and_never_repairs_the_day(box):
    box.held("p" * 3)
    bad, later, day = box.run(told(B)), SIX + timedelta(hours=1), timedelta(days=1)
    assert (bad["result"], bad["row"]["days"], action_probe.newest_good(box.state, P, SIX, 36)) == ("failed", 0, None)
    good = box.run(told(at=later), later, "hand")
    assert (good["result"], good["day_result"], good["row"]) == ("passed", "failed", bad["row"])
    assert action_probe.newest_good(box.state, P, later, 36) == later
    assert box.run(told(at=SIX + day), SIX + day)["row"] == {"days": 1, "needed": 14, "last_day": "2027-01-15"}


@pytest.mark.parametrize("got", [A, B])
@pytest.mark.parametrize("ahead", [0, 200])
@pytest.mark.parametrize("age, right", [(3600, True), (3601, False), (0, True), (-300, True), (-301, False)])
def test_the_age_counts_from_the_start_that_the_ledger_stamps(box, got, ahead, age, right):
    box.held("p", SIX + timedelta(days=1))  # its line stands at ``SIX``
    seen = box.run(told(got, SIX - timedelta(seconds=age)), SIX - timedelta(seconds=ahead, microseconds=-999_999))
    why = "account_mismatch" if got == B else None if right else "observed_too_old"
    assert (seen["started_at"], seen["reasons"]) == (stamp(SIX), [why] if why else [])
    assert seen["result"] == {None: "passed", "observed_too_old": "partial"}.get(why, "failed")


GOOD = told()["accounts"][0]
FORMS = [{}, [], "", 0, False, GOOD, [told()], {**told(), "more": 1}, {"accounts": [GOOD]}, {"probe_form": "vnx-probe/1"},
         *({**told(), "probe_form": form} for form in ("vnx-probe/2", None, 1, ["vnx-probe/1"])),
         *({**told(), "accounts": rows} for rows in (None, {}, "", GOOD, [None], [[]], [GOOD, GOOD], [GOOD, told(B)["accounts"][0]])),
         *({**told(), "accounts": [{k: v for k, v in GOOD.items() if k != name}]} for name in GOOD), told(more=1),
         *(told(account_ref=ref) for ref in (B, "box-z", TOKEN, "a@example.org", None, 1, [A])),
         *(told(got) for got in (None, "", 1, [A], "a@example.org", "../a", TOKEN)),
         *(told(observed_at=at) for at in (None, 1, "", "2027-01-14", "2027-01-14T06:00:00", "2027-02-30T06:00:00Z", "2027-1-14T06:00:00Z")),
         told(error="login_failed"), *(told(None, error=why) for why in ("", 1, True, [], "account_mismatch", "observed_too_old", "Login_failed"))]


@pytest.mark.parametrize("observed", FORMS)
def test_another_form_of_the_input_is_no_run(box, observed):
    box.no(BAD, observed)
    assert not box.probe.exists()  # so no proposal of the probe either
    box.held("p")
    box.no(BAD, observed)


@pytest.mark.parametrize("today", ["2027-01-05", "2027-03-29", "2027-11-01"])  # a new year, and both changes of the clock
@pytest.mark.parametrize("days, good, row, day", [
    ("p" * 13, True, 14, "passed"), ("p" * 13, False, 13, "partial"), ("b" * 13, True, 14, "passed"), ("", True, 1, "passed"),
    ("", False, 0, "partial"), ("pp.p", True, 2, "passed"), ("ppap", True, 2, "passed"), ("ppfp", True, 2, "passed"),
    ("ppx", True, 1, "passed"), ("pp.", True, 1, "passed"), ("pp.", False, 0, "partial"), ("ppa", False, 0, "partial"),
    ("ppx", False, 0, "partial")])
def test_the_row_of_good_days(box, today, days, good, row, day):
    # Half past midnight on the clock of a summer: in UTC it is the day before.
    now = datetime.fromisoformat(today + "T00:30:00+02:00") + timedelta(days=1)
    box.held(days, now.astimezone(timezone.utc))
    got, last = box.run(told(at=now) if good else None, now), str(date.fromisoformat(today) - timedelta(days=not good)) if row else None
    assert (got["day"], got["day_result"], got["row"]) == (today, day, {"days": row, "needed": 14, "last_day": last})


@pytest.mark.parametrize("second, row, open_", [(A, (3, "2027-01-15"), True), (B, (0, None), False), (None, (2, "2027-01-14"), True)])
def test_a_run_over_midnight_and_one_beside_it_count_each_other(box, monkeypatch, second, row, open_):
    box.held("p")
    late, half, beside = SIX.replace(hour=23, minute=59, second=50), action_probe._half, []
    after = late + timedelta(seconds=20)

    def slow(*args):
        monkeypatch.setattr(action_probe, "_half", half)
        beside.append(box.run(second and told(second, after), after))
        return half(*args)
    monkeypatch.setattr(action_probe, "_half", slow)
    got = box.run(told(at=late), late)
    assert (got["started_at"], got["day"], got["day_result"]) == (stamp(late), "2027-01-14", "passed")
    assert (got["row"]["days"], got["row"]["last_day"]) == row and bool(got["good_until"]) == open_
    assert beside[0]["day"] == "2027-01-15" and beside[0]["row"]["days"] == (second == A)


def test_a_damaged_ledger_takes_no_run_and_a_repaired_one_starts_again(box):
    box.held("p" * 5)
    box.probe.write_bytes(box.probe.read_bytes() + b"x\n")
    box.no("ledger_damaged", told())
    r.repair(box.probe, P, basis="damaged", expected=(), now=SIX)
    assert [box.run(seen)["row"]["days"] for seen in (None, told())] == [0, 1]


def test_each_reason_once_in_the_order_of_the_adr_and_failed_wins(box, monkeypatch):
    whys = ("account_not_in_table", "read_failed", "login_failed", "login_failed")
    box.bound(client_account_rules=[{**PAIR, "accounts": [f"box-{n}" for n in range(7)]}, {**PAIR, "client": None, "accounts": ["box-0"]}])
    rows = [{**GOOD, "account_ref": f"box-{n}", "observed_account": None, "error": why} for n, why in enumerate(whys)]
    rows += [{**GOOD, "account_ref": "box-4", "observed_account": "box-4", "observed_at": "2027-01-14T04:00:00Z"}]
    got, order = box.run({**told(), "accounts": rows}), ["account_not_observed", "observed_too_old", *whys[2::-1]]
    assert (got["result"], got["reasons"], len(got["observed_half"]["accounts"])) == ("partial", order, 7)
    monkeypatch.setattr(action_accounts, "_judged", lambda *_: None)
    wrong = ["check_failed:wrong_account_offer", "check_failed:real_pairs"]
    for more, seen in ([], "partial"), ([{**rows[4], "account_ref": "box-5"}], "failed"):  # another account, and an old reading
        got = box.run({**told(), "accounts": rows + more})
        assert (got["result"], got["observed_half"]["result"]) == ("failed", seen)
        assert got["reasons"] == order + ["account_mismatch"] * len(more) + wrong


def test_a_run_that_is_refused_leaves_no_result(box, monkeypatch):
    box.no("input_invalid", None, trigger="cron")
    box.held("p")
    box.no("clock_went_back", None, when=SIX - timedelta(days=2))
    half = action_probe._half
    monkeypatch.setattr(action_probe, "_half", lambda *args: (half(*args), turn(box, "off"))[0])
    with pytest.raises(ac.ActionRefused, match="^box_off$"):  # the switch went off during the checks
        box.run(told())
    assert box.probe.read_bytes().count(b"probe_result") == 1
