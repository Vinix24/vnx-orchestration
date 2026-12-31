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
