"""OI-3842: independent behavior checks for secret names and four-group edges."""

import pytest

import provider_reachability as pr
import secret_patterns as sp


@pytest.mark.parametrize("suffix", ["_pass", "_passwd", "_passphrase"])
def test_each_pass_name_masks_an_assigned_value(suffix):
    name = "mail" + suffix
    value = "zq9" * 3  # Shorter than the environment-value redaction threshold.
    assert pr._scrub(f"{name}={value}") == f"{name}=[redacted]"


@pytest.mark.parametrize("suffix", ["_pass", "_passwd", "_passphrase"])
def test_each_pass_env_name_masks_its_literal_value(suffix, monkeypatch):
    value = "wv8" * 5
    monkeypatch.setenv("MAIL" + suffix, value)
    assert pr._scrub(f"provider refused {value}") == "provider refused [redacted]"


def test_four_groups_need_a_word_boundary_after_the_last_group():
    name = "mail" + "_password"
    value = " ".join(c * 4 for c in "qzxv")
    assert sp.mask(f"{name}: {value}.") == f"{name}: <secret>."
    neighbour = f"{name}: {value}x."
    assert sp.find(neighbour) == []
    assert sp.mask(neighbour) == neighbour


def test_a_capital_letter_is_not_part_of_a_four_group_value():
    name = "mail" + "_password"
    value = " ".join(c * 4 for c in "qzxv")
    assert sp.mask(f"{name}: {value}") == f"{name}: <secret>"
    neighbour = f"{name}: {value[0].upper()}{value[1:]}"
    assert sp.find(neighbour) == []
    assert sp.mask(neighbour) == neighbour


@pytest.mark.parametrize("quote", ['"', "'"])
def test_a_quote_after_equals_masks_the_whole_shell_value(quote):
    name = "mail" + "_password"
    value = " ".join(c * 4 for c in "qzxv")
    # The four groups must not end the mask before the quoted suffix.
    text = f"{name}={quote}{value} tail{quote} next"
    assert sp.mask(text) == f"{name}=<secret> next"
    neighbour = f"note={quote}{value} tail{quote} next"
    assert sp.find(neighbour) == []
    assert sp.mask(neighbour) == neighbour


_GROUPS = " ".join(c * 4 for c in "qzxv")


@pytest.mark.parametrize(
    "name",
    ["api" + "key", "api_" + "key", "api-" + "key", "to" + "ken", "sec" + "ret", "pass" + "word",
     "mail_" + "pass", "mail_" + "passwd", "mail_" + "passphrase"],
)
@pytest.mark.parametrize("sign", ["=", ": ", ":\t"])
def test_the_scrubber_takes_four_groups_whole(name, sign):
    assert pr._scrub(f"{name}{sign}{_GROUPS} next") == f"{name}{sign}[redacted] next"


@pytest.mark.parametrize("quote", ['"', "'"])
def test_the_scrubber_takes_quoted_four_groups_whole(quote):
    name = "pass" + "word"
    assert pr._scrub(f"{name}={quote}{_GROUPS}{quote} next") == f"{name}=[redacted] next"


def test_three_groups_stay_and_a_fifth_group_is_outside_the_value():
    # The shared form is exactly four: three is ordinary text, a fifth is the next word.
    name = "pass" + "word"
    three = f"{name}: {_GROUPS[:14]}"
    assert pr._scrub(three) == three
    assert pr._scrub(f"{name}: {_GROUPS} wwww") == f"{name}: [redacted] wwww"


def test_a_sentence_without_a_secret_stays_readable():
    text = "to" + "ken limit: this is four word text here"
    assert pr._scrub(text) == text


def test_the_stored_detail_of_a_failed_probe_holds_no_four_group_value(tmp_path):
    name = "SOME_" + "PASSWORD"
    record = pr.record_unreachable(
        "kimi", pr.REASON_AUTH_401, f"401 {name}={_GROUPS} refused", source="probe", state_dir=tmp_path,
    )
    assert record is not None
    assert record.detail == f"401 {name}=[redacted] refused"
    stored = "".join(p.read_text() for p in tmp_path.rglob("*") if p.is_file())
    assert "[redacted]" in stored and _GROUPS not in stored
