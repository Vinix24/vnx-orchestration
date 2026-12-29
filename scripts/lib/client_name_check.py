"""Client domains in a text that would go to an outside reviewer (ADR-117 decision 3, OI-3794 part 1).

The files stand in ``client_name_lists`` of the content boundary file; ``content_class`` describes their form. They are read
again for every start. Nothing of them is logged, printed or put in an exception text: an error names a file and a row by position.

Known limits: a loose client name, a domain in its ``xn--`` form, one broken over two lines, and one with a third word glued
behind its last dot (``client.example.Then``), which reads as another domain.
"""
import hashlib
import re
import sys
import unicodedata
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import FrozenSet, Iterable, Iterator, List
from urllib.parse import unquote

MAX_DOMAIN = 253  # the limit of DNS; it also bounds the work on one long word
_RUN = re.compile(r"[\w.-]+")  # one class and no nesting: linear on a long line without a dot
_ESCAPE = re.compile(r"\\(?:[nrtbf]|u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2})")
_FINGERPRINT = re.compile(r"[0-9a-fA-F]{12}")
_absent_notice_given = False


class NameListUnusable(Exception):
    """A list that cannot be trusted. The message holds positions and kinds, never a value or a path."""


@dataclass(frozen=True, repr=False)  # no repr: it would print the names
class ClientNames:
    domains: FrozenSet[str]
    fingerprints: FrozenSet[str]
    own: FrozenSet[str]


def notice_absent() -> None:
    """One line per process when the boundary file names no list."""
    global _absent_notice_given
    if not _absent_notice_given:
        print("warning: client_name_lists is not configured; no review text is checked for client domains", file=sys.stderr)
    _absent_notice_given = True


def _words(text: str) -> Iterator[str]:
    """Every domain-like word in small letters. ``_`` ends a word, and so does a ``-`` before or behind it (a removed diff line)."""
    for run in _RUN.findall(unicodedata.normalize("NFC", text.lower()).replace("_", " ")):
        if "." in run:
            yield from (word for part in run.split("..") if "." in (word := part.strip(".-")))


def _endings(word: str) -> Iterator[str]:
    """The word and each of its endings of two parts or more, the shortest first."""
    at = word.rfind(".")
    while at > 0 and len(word) - at <= MAX_DOMAIN:
        at = word.rfind(".", 0, at)
        yield word[at + 1:].lstrip("-")


def _fingerprint(domain: str) -> str:
    return hashlib.md5(domain.encode("utf-8"), usedforsecurity=False).hexdigest()[:12]  # a lookup key, no protection


def _domains(raw: object, where: str) -> List[str]:
    """The domains in small letters. One that no word of a text can equal (a URL, a loose name) would never count: malformed."""
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise NameListUnusable(f"{where} is not a list of strings")
    found = [unicodedata.normalize("NFC", item.lower()) for item in raw]
    if not all(len(item) <= MAX_DOMAIN and list(_words(item)) == [item] for item in found):
        raise NameListUnusable(f"{where} holds something that is no domain")
    return found


def _read(path: Path) -> object:
    import yaml

    class Strict(yaml.SafeLoader):
        def construct_mapping(self, node, deep=False):
            keys = [key.value for key, _ in node.value if isinstance(key, yaml.ScalarNode)]
            if len(set(keys)) != len(keys):  # YAML would let the last one win in silence
                raise NameListUnusable("a field stands twice in one mapping")
            return super().construct_mapping(node, deep)

    if not path.is_file():  # also a pipe, which would never answer
        raise NameListUnusable("it is absent or no file")
    return yaml.load(path.read_text(encoding="utf-8"), Loader=Strict)


def _parse(data: object) -> ClientNames:
    if not isinstance(data, dict):
        raise NameListUnusable("it is no mapping")
    rows, prints = data.get("clients", []), data.get("domain_fingerprints", [])
    if not isinstance(rows, list):
        raise NameListUnusable("clients is not a list")
    domains: List[str] = []
    for number, row in enumerate(rows, 1):  # a client without a domain says so with an empty list
        domains += _domains(row.get("domains") if isinstance(row, dict) else None, f"domains of client {number}")
    if not isinstance(prints, list) or not all(isinstance(item, str) and _FINGERPRINT.fullmatch(item) for item in prints):
        raise NameListUnusable("domain_fingerprints is not a list of 12 hexadecimal characters in quotes")
    own = _domains(data.get("own_domains", []), "own_domains")
    if not (domains or prints or own):
        raise NameListUnusable("it holds no domain and no fingerprint")
    return ClientNames(frozenset(domains), frozenset(item.lower() for item in prints), frozenset(own))


def load_names(paths: Iterable[Path]) -> ClientNames:
    """All files together, as they are now. Raises ``NameListUnusable`` when one of them cannot be used."""
    lists = []
    for number, path in enumerate(paths, 1):
        try:
            lists.append(_parse(_read(path)))
            continue
        except NameListUnusable as exc:
            problem = str(exc)
        except Exception as exc:  # every failure refuses, ImportError without PyYAML too
            problem = type(exc).__name__  # the message of a YAML error quotes the file
        raise NameListUnusable(f"file {number}: {problem}")  # outside the except: no context with the file in it
    return ClientNames(*(frozenset().union(*(getattr(names, key) for names in lists)) for key in ("domains", "fingerprints", "own")))


def _count(text: str, names: ClientNames) -> int:
    total = 0
    for word, times in Counter(_words(text)).items():
        endings = set(_endings(word))
        if not endings & names.own and (endings & names.domains or any(_fingerprint(e) in names.fingerprints for e in endings)):
            total += times
    return total


def client_places(text: str, names: ClientNames) -> int:
    """How many words of ``text`` are a client domain or below one. An own domain covers its subdomains and never counts.
    Also read with ``%2F`` and a written ``\\n`` decoded: both glue a character to the domain behind them."""
    decoded = _ESCAPE.sub(" ", unquote(text) if "%" in text else text)
    return max(_count(form, names) for form in {text, decoded})
