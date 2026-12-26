"""The clients that said no to AI, read from the operator's list outside this repository.

``client_refusal_list`` in the content boundary file names the list. It is read again for every
session and is never copied into a store or a cache. A session that names a refused client waits
(``client_refused``). A list that cannot be trusted holds sessions back: ``refusal_list_unusable``
every session, ``refusal_list_incomplete`` (a refused client without a folder) every client session.

Known limits: another spelling of the name that has no folder or domain is not found, nor is a name
written together with another word or number (``exampleclient2026``) or a domain in its ``xn--``
form. A name in an injected text (a meta record or a system reminder) that the summary cuts in half
at character 200 is not found. A short or common name holds more sessions than it should; the counts
show it.
"""

import os
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Iterator, List, Optional, Set, Tuple
from urllib.parse import unquote

import content_class

CLIENT_REFUSED = "client_refused"
UNUSABLE = "refusal_list_unusable"
INCOMPLETE = "refusal_list_incomplete"

# The list belongs to another program, so its field names and values are Dutch; all of them stand here.
VERSION_FIELD, RULES_FIELD, NAME_FIELD, DOMAINS_FIELD, CONSENT_FIELD = (
    "versie", "regels", "naam", "domeinen", "toestemming")
YES, NO = "ja", "nee"

_RUN = re.compile(r"[^\W_]+")
_NON_ASCII = re.compile(r"[^\x00-\x7f]")
_ESCAPED_SPACE = re.compile(r"\\[nrt]")


@dataclass(frozen=True)
class Refusals:
    state: str = ""  # "", UNUSABLE or INCOMPLETE
    error: str = ""  # the kind of error and a rule's position, never a value from the list
    pattern: Optional[re.Pattern] = None  # the words of every refused client

    def named_in(self, texts: Iterable[str]) -> bool:
        return self.pattern is not None and any(
            self.pattern.search(_normalise(form)) for text in texts for form in _spellings(text))


class _Broken(Exception):
    """The list breaks its own form; the message holds no value from the file."""


def _normalise(text: str) -> str:
    """NFKD without marks and invisible characters, casefolded."""
    if text.isascii():
        return text.casefold()
    folded = unicodedata.normalize("NFKD", unicodedata.normalize("NFKD", text).casefold())
    return _NON_ASCII.sub(lambda m: "" if unicodedata.category(m[0]) in ("Mn", "Cf") else m[0], folded)


def _spellings(text: str) -> Iterator[str]:
    """The text, and the text with ``%20`` and a written ``\\n`` decoded: both glue a character to the next word."""
    yield text
    decoded = _ESCAPED_SPACE.sub(" ", unquote(text) if "%" in text else text)
    if decoded != text:
        yield decoded


def _runs(text: str) -> List[str]:
    return _RUN.findall(_normalise(text))


def _read_rules(path: Path) -> List[Tuple[str, List[str], bool]]:
    """(name, domains, refused) per rule. Raises on anything that is not exactly the known form."""
    import yaml

    class Strict(yaml.SafeLoader):
        def construct_mapping(self, node, deep=False):
            keys = [(key.tag, key.value) for key, _ in node.value if isinstance(key, yaml.ScalarNode)]
            if len(set(keys)) != len(keys):  # YAML would let the last one win in silence
                raise _Broken("a field stands twice in one mapping")
            return super().construct_mapping(node, deep)

    data = yaml.load(path.read_text(encoding="utf-8"), Loader=Strict)
    if not isinstance(data, dict) or type(data.get(VERSION_FIELD)) is not int or data[VERSION_FIELD] != 1:
        raise _Broken("unsupported version")
    if not isinstance(data.get(RULES_FIELD), list):
        raise _Broken("the rules are not a list")
    return [_read_rule(rule, number) for number, rule in enumerate(data[RULES_FIELD], 1)]


def _read_rule(rule: object, number: int) -> Tuple[str, List[str], bool]:
    fields = rule if isinstance(rule, dict) else {}  # no mapping: every check below fails
    name, domains, consent = (fields.get(key) for key in (NAME_FIELD, DOMAINS_FIELD, CONSENT_FIELD))
    words = [name, *domains] if isinstance(domains, list) and domains else [None]
    if not all(isinstance(word, str) and _runs(word) for word in words) or consent not in (YES, NO):
        raise _Broken(f"rule {number} is malformed")
    return name, domains, consent == NO


def _subfolders(folder: Path) -> Iterator[Path]:
    try:
        yield from [entry for entry in folder.iterdir() if entry.is_dir()]
    except OSError:  # vnx-silent-except: a folder that is not found makes its rule incomplete, which holds sessions
        return


def _client_folders(boundary: content_class.Boundary) -> Set[str]:
    """The names of every client root, the folders in it and the folders in those."""
    roots = {*boundary.client_roots,
             *(path for cls, path in boundary.written_roots if cls == content_class.CLIENT)}
    level = [root for root in roots if root.is_dir()]
    names = {root.name for root in level}
    for _ in range(2):
        level = [child for folder in level for child in _subfolders(folder)]
        names.update(folder.name for folder in level)
    return names


def _word(word: str) -> str:
    return r"[\W_]*".join(map(re.escape, _runs(word)))


def _from_rules(rules: List[Tuple[str, List[str], bool]], boundary: content_class.Boundary) -> Refusals:
    refused = [(number, name, domains) for number, (name, domains, no) in enumerate(rules, 1) if no]
    if not refused:
        return Refusals()
    folders = {}
    for folder in _client_folders(boundary):
        folders.setdefault("".join(_runs(folder)), set()).add(folder)
    words: Set[str] = set()
    without_folder = []
    for number, name, domains in refused:
        own = folders.get("".join(_runs(name)), set())
        if not own:
            without_folder.append(number)
        words.update(map(_word, (name, *domains, *own)))
    pattern = re.compile(rf"(?<![^\W_])(?:{'|'.join(sorted(words))})(?![^\W_])")
    if without_folder:
        return Refusals(INCOMPLETE, f"no client folder for rule {', '.join(map(str, without_folder))}", pattern)
    return Refusals(pattern=pattern)


def load_refusals(boundary: content_class.Boundary) -> Optional[Refusals]:
    """The list as it is now, or None when the boundary file names none."""
    if not boundary.configured and boundary.file_state == "unusable":
        return Refusals(UNUSABLE, "the content boundary file cannot be read")
    if boundary.client_refusal_list_error:
        return Refusals(UNUSABLE, boundary.client_refusal_list_error)
    if boundary.client_refusal_list is None:
        return None
    try:
        return _from_rules(_read_rules(boundary.client_refusal_list), boundary)
    except _Broken as exc:
        return Refusals(UNUSABLE, str(exc))
    except Exception as exc:  # every failure closes: ValueError for a date, ImportError without PyYAML
        return Refusals(UNUSABLE, type(exc).__name__)  # the message of a YAML error quotes the file


def input_strings(value: object) -> Iterator[str]:
    """Every string of a tool input, keys and values. Its JSON text would glue ``\\n`` to a name."""
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            yield item
        elif isinstance(item, dict):
            pending.extend((*item.keys(), *item.values()))
        elif isinstance(item, list):
            pending.extend(item)


def folder_spellings(*places: str) -> Iterator[str]:
    """Each folder of the session as written and as its real path."""
    for place in filter(None, places):
        yield place
        yield os.path.realpath(os.path.expanduser(place))
