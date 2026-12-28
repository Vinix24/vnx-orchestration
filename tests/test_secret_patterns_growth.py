"""secret_patterns: masking takes time in proportion to the text, and masks what it did before."""

import re
import sys
import time

import pytest
from test_secret_patterns import Q40, TOKENS, sp


# jwt and long_value before a word was tried only once: what is masked may not change.
_C = r"[A-Za-z0-9_+/=-]"
UNANCHORED_REST = {
    "jwt": (re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"), "<secret>"),
    "long_value": (
        re.compile(r"(=)(?!<secret>)(?=(?:\$?[\"'])?" + _C + r"{40,})|(\b[A-Za-z][\w-]*:[ \t]+)(?!<secret>)(?=" + _C + r"{40,})\S+"),
        lambda m: (m.group(1) or m.group(2)) + "<secret>",
    ),
}
WORDS = [
    "--Header: " + Q40, "1-a:\t" + Q40 + ",x", "1a: " + Q40, "_a: " + Q40, "é-a: " + Q40, "a:b: " + Q40, "a: " + Q40[1:],
    "a: <secret>", "x='" + Q40 + "'", "==" + Q40, "x=$" + Q40, "--x-" + TOKENS["jwt"] + "-t y",
    *(w.replace("@", "eyJ") for w in ("x@a.b.c", "é@a.b.c", "@.@a.b.c", "@-@a.b", "@a.@b.c.d.e", "x@-@a.b.c")),
]


@pytest.mark.parametrize("name", list(UNANCHORED_REST))
def test_anchored_word_patterns_mask_what_the_unanchored_ones_did(name):
    new = next(p for p in sp.PATTERNS if p.name == name)
    old, repl = UNANCHORED_REST[name]
    for text in WORDS + ["\n".join(WORDS), " ".join(WORDS)]:
        assert new.regex.sub(new.repl, text) == old.sub(repl, text), text
        assert bool(new.regex.search(text)) == bool(old.search(text)), text


# Without a token no value is masked; one on the next line makes mask read the values before it.
ENDS = ["", "\n" + TOKENS["sk"]]


def _calls(text):
    count = 0

    def on_event(_frame, event, _arg):
        nonlocal count
        count += event in ("call", "c_call")

    before = sys.getprofile()
    sys.setprofile(on_event)
    try:
        sp.mask(text)
    finally:
        sys.setprofile(before)
    return count


@pytest.mark.parametrize("unit", ["='", '="', "=`", "=$(", "=(", '="$('])
def test_value_reading_grows_with_the_length(unit):
    small, large = ([_calls(unit * (n // len(unit)) + end) for end in ENDS] for n in (1024, 4096))
    assert all(b <= 6 * a for a, b in zip(small, large)), (small, large)


def _seconds(text):
    def once():
        start = time.process_time()
        sp.mask(text)
        sp.find(text)
        return time.process_time() - start

    return min(once() for _ in range(3))


# Work inside one regex match makes no calls, so only time shows it: linear is a factor 4, quadratic 16.
@pytest.mark.parametrize("unit", ["a-", "=", "KEY-", "eyJ-", "eyJa.", "sk-", "xoxa-", "Bearer ", "-----BEGIN A", "a: "])
def test_patterns_grow_with_the_length(unit):
    small, large = (_seconds(unit * (n // len(unit)) + ENDS[1]) for n in (20_000, 80_000))
    assert large <= 8 * small, (small, large)


def test_no_nesting_depth_makes_mask_fail():
    nested = '"$(' * 100_000 + TOKENS["sk"]
    assert sp.mask(nested) == "<secret>" and sp.mask("x " + nested + ")") == "x <secret>"
    assert sp.mask("REF=" + "$(" * 100_000 + TOKENS["sk"] + "\nnext") == "REF=<secret>\nnext"
