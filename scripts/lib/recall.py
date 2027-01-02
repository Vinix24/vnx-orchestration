"""``vnx recall``: full-text search over the decisions, questions and messages of one project. Reads only, stores nothing.
"Nothing found" stands only when every source was read; a row that holds a secret shows its number and source, never its text."""
from __future__ import annotations

import importlib
import os
import re
import sqlite3
import unicodedata
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Sequence, Tuple

import agent_messages as am
import operator_queue as oq
import secret_patterns

EXIT_CODES = {"read": 0, "empty": 0, "partly": 3, "unreadable": 5}  # the highest of the sources counts
STOP_WORDS = frozenset("""aan als bij dan dat der deze die dit door een geen had heb heeft het hoe kan maar met naar niet nog ook onze
    over van voor waar waarom wanneer was wat welke wie wordt zijn and are can did does for from has have how not our that the this was were what
    when where which who why will with you""".split())
STATES = {"geldig": "valid", "te_herzien": "review due", "ingetrokken": "withdrawn", "beantwoord": "answered", "vervallen": "expired"}
_NUMBER = re.compile(r"(?<![\w-])(?:(B-\d{8}-[0-9a-f]{8}|M-[0-9a-f]{16}|[0-9a-f]{16})|#(\d+)|(?:programmabesluit|besluit|"
                     r"beslissing|decision|vraag|question|punt|point|bericht|message|adr|oi|pr)[\s:#-]*(\d+))(?!\w|[.,]\d)", re.I | re.A)

class SourceFailed(Exception): """A source that cannot be read. The text is a fixed reason, never content."""
class NoWords(ValueError): """The question holds no word to search for."""
Row = NamedTuple("Row", [("source", str), ("number", str), ("date", str), ("state", str), ("text", str), ("withheld", bool)])
Found = Tuple[List[Row], List[str]]  # the rows, and what is missing

def _clean(text: str) -> str:
    return " ".join("".join(c if c.isprintable() else " " for c in text).split())

def _row(source: str, number: str, date: str, state: str, *texts: Any) -> Row:
    text = _clean(raw := "\n".join(str(text) for text in texts if text))
    return Row(source, number, date, state, text, bool(secret_patterns.find(raw) or secret_patterns.find(text)))

def _reachable(path: Path) -> Path:
    """An absent ledger is an empty one; a link to nothing, a folder, or a parent that cannot be listed cannot be read."""
    if os.path.lexists(path.parent) and path.name in os.listdir(path.parent) and not path.is_file():
        raise SourceFailed("the ledger is not a file")
    return path

def _not_parsed(numbers: Sequence[int]) -> List[str]:
    return [f"cannot be parsed: line {', '.join(map(str, numbers))}"] if numbers else []

def _decisions(logdir_of: Callable[[], Tuple[Optional[Path], str]]) -> Found:
    register = importlib.import_module("besluiten_adapter")  # puts the package on the path
    logdir, _ = logdir_of()
    if logdir is None: raise SourceFailed("no checkout of this project is known")
    result = register.lees(_reachable(logdir / "besluiten.ndjson"))
    about: Dict[str, List[dict]] = {}  # the lines that count for one decision: ``stand`` over all lines is quadratic
    for _, line in result.regels:
        for bid in {line["betreft"], line.get("vervangt")} - {None}:
            about.setdefault(bid, []).append(line)
    rows, today = {}, datetime.now(timezone.utc).strftime("%Y-%m-%d")
    for _, line in result.regels:
        bid = line["betreft"]
        if line["event"] != "vastgelegd" or bid in rows: continue
        stand = register.stand(about[bid], bid, today)
        state = f"replaced by {stand.door}" if stand.naam == "vervangen" else STATES.get(stand.naam, "unknown")
        later = [x.get(name) for x in about[bid] if x["betreft"] == bid != x.get("besluit_id") for name in ("reden", "waarom")]
        rows[bid] = _row("decisions", bid, line["besloten_op"][:10], state, line["titel"], line["besluit"], line["waarom"],
                         *(text for option in line["alternatieven"] for text in option.values()), line["terugweg"], *later,
                         line["bron"]["citaat"], line["bron"]["ref"], line.get("vervangt"), *line["links"], *line["tags"])
    return list(rows.values()), _not_parsed([n for n, _ in result.ongeldig]) + ["a torn last line"] * bool(result.afgescheurd)

def _questions(project_id: str) -> Found:
    _reachable(oq.state_dir_for(project_id) / oq.LEDGER_FILENAME)
    lines: Dict[Tuple[str, Any], List[dict]] = {}
    for line in oq.read_lines(project_id):
        lines.setdefault((line["kind"], line.get("point_id")), []).append(line)
    rows = []
    for pid, point in [(pid, found[0]) for (kind, pid), found in lines.items() if kind == "opened"]:
        answers, closed = lines.get(("answer", pid), []), lines.get(("closed", pid), [])
        state = STATES.get(closed[0]["uitkomst"], "unknown") if closed else "answered" if answers else "open"
        rows.append(_row("questions", pid, str(point["asked_at"])[:10], state, point["vraag"],
                         *(f"→ {a['citaat']}" for a in answers), point.get("advice"), point["sluit_bij"], point.get("kopieerblok"),
                         point["ref"], point.get("about"), *(c["bewijs"] for c in closed)))
    return rows, []

def _messages(project_id: str, cwd: Path) -> Found:
    items, damaged = am.role_messages(am.msg_dir(), cwd=cwd, project=project_id)
    refused = Counter(item["reason"] for item in items if "reason" in item)
    rows = [_row("messages", m["message_id"], m["ts"][:10], m["state"], m["body"], *(h["note"] for h in m["history"]),
                 m["ref"], m["reply_to"]) for m in items if "reason" not in m]
    return rows, [f"{n} withheld by the read check: {code}" for code, n in refused.items()] + _not_parsed(damaged)

def _also(source: str, path: Path) -> Found:
    if not path.is_file(): raise SourceFailed("the file is absent")
    text, rows = path.read_bytes().decode("utf-8-sig"), []
    for part in re.split(r"(?m)^## +", text)[1:]:
        number, date = re.match(r"#?([0-9]+)(?!\w|[-.,:/][0-9])", part), re.search(r"\d{4}-\d{2}-\d{2}", part.split("\n", 1)[0])
        rows.append(_row(source, number.group(1) if number else "-", date.group(0) if date else "-", "-", part))
    return rows, ["the file has text and no '## ' heading"] if text.strip() and not rows else []

def _read(name: str, reader: Callable[[], Found]) -> Tuple[List[Row], Dict[str, Any]]:
    """The rows of one source and its state. Any failure is ``unreadable`` with a reason that holds no content."""
    try:
        rows, missing = reader()
        return rows, {"source": name, "state": "partly" if missing else "read" if rows else "empty", "rows": len(rows), "missing": missing}
    except SourceFailed as exc:
        reason = str(exc)
    except am.Refused as exc:
        reason = ("the caller holds no role: " if exc.code in am.ROLE_CODES else "refused: ") + exc.code
    except oq.QueueUnreadable as exc:
        reason = _not_parsed([exc.line])[0] if exc.line else "the ledger cannot be read"
    except Exception as exc:
        reason = f"module {exc.name} is not installed" if isinstance(exc, ImportError) else f"the reader failed: {type(exc).__name__}"
    return [], {"source": name, "state": "unreadable", "rows": None, "missing": [reason]}

def parse(question: str) -> Tuple[List[str], List[str]]:
    """The numbers that are asked for and the other words. A number between other words is one of those words."""
    question = unicodedata.normalize("NFC", question)
    question = re.sub(r"[\s#]*([0-9]+)", r" #\1", question) if re.fullmatch(r"[\s#0-9]+", question) else question
    asked = [next(filter(None, m.groups())).lower() for m in _NUMBER.finditer(question)]
    words = re.findall(r"[^\W_]+", _NUMBER.sub(" ", question).lower())
    words = [word for word in words if (len(word) > 2 or word.isdigit()) and word not in STOP_WORDS]
    if not asked and not words: raise NoWords("no word to search for: give a number, or a word of three letters or more")
    return list(dict.fromkeys(asked)), list(dict.fromkeys(words))

def _match(rows: Sequence[Row], words: Sequence[str]) -> Tuple[Dict[int, int], set]:
    """Row -> place of its first match, by relevance; and the rows that hold every word."""
    if not words: return {}, set(range(len(rows)))
    phrases = [f'"{word}"' + "*" * (len(word) >= 5 and word.isalpha()) for word in words]  # quoted: never FTS syntax
    base = sqlite3.connect(":memory:")
    base.execute("CREATE VIRTUAL TABLE r USING fts5(text, tokenize = 'unicode61 remove_diacritics 2')")
    base.executemany("INSERT INTO r(rowid, text) VALUES (?, ?)", ((i, row.text) for i, row in enumerate(rows)))
    ranked = "SELECT rowid, highlight(r, 0, char(2), '') FROM r WHERE r MATCH ? ORDER BY bm25(r), rowid"
    at = {i: marked.find("\x02") for i, marked in base.execute(ranked, (" OR ".join(phrases),))}
    return at, {i for (i,) in base.execute("SELECT rowid FROM r WHERE r MATCH ?", (" AND ".join(phrases),))}

def search(rows: Sequence[Row], question: str) -> Tuple[List[Tuple[Row, int]], bool]:
    """(row, place of the first match) in order, and whether one row holds all the words of the question."""
    asked, words = parse(question)
    at, whole = _match(rows, words)
    tier, rank = dict.fromkeys(at, 2), {i: n for n, i in enumerate(at)}
    for number in asked:
        named = re.compile(rf"(?<!\w)(?<![0-9][.,]){re.escape(number)}(?!\w|[.,][0-9])", re.I)
        for i, row in enumerate(rows):
            own, hit = row.number.lower() == number, named.search(row.text)
            if own or hit: at[i], tier[i] = hit.start() if hit else 0, min(tier.get(i, 2), 0 if own else 1)
            else: whole.discard(i)
    newest = sorted(at, key=lambda i: rows[i].date, reverse=True)  # decides only between equals
    return [(rows[i], at[i]) for i in sorted(newest, key=lambda i: (tier[i], rank.get(i, len(rows))))], bool(whole & set(at))

def _hit(row: Row, at: int) -> Dict[str, Any]:
    if row.withheld: return {"source": row.source, "number": row.number, "withheld": True}
    start = max(0, min(at - 60, len(row.text) - 198))  # at most 200 characters, with an ellipsis on both sides
    end = start + 198
    return {**row._asdict(), "excerpt": "…" * (start > 0) + row.text[start:end] + "…" * (end < len(row.text))}

def _guarded(value: Any) -> Any:
    """The last check before anything leaves: no text with a secret, whatever its field."""
    if isinstance(value, (dict, list)):
        return {k: _guarded(v) for k, v in value.items()} if isinstance(value, dict) else [_guarded(v) for v in value]
    return "(withheld)" if isinstance(value, str) and secret_patterns.find(value) else value

def recall(question: str, *, project_id: str, logdir_of: Callable[[], tuple], cwd: Path,
           also: Sequence[str] = (), limit: int = 10) -> Tuple[Dict[str, Any], int]:
    """The answer and the exit code."""
    found = [_read("decisions", lambda: _decisions(logdir_of)), _read("questions", lambda: _questions(project_id)),
             _read("messages", lambda: _messages(project_id, cwd))]
    for path in dict.fromkeys(also):
        name = _guarded(_clean(f"also {path}"))
        found.append(_read(name, lambda: _also(name, Path(path))))
    code = max(EXIT_CODES[source["state"]] for _, source in found)
    hits, exact = search([row for rows, _ in found for row in rows], question)
    head = ("Rows that match:" if exact else "No row holds every word of the question; these come closest:" if hits else
            "No hit in what could be read; the end says what is missing." if code else "Nothing found.")
    return _guarded({"message": head, "exact": exact, "hits": [_hit(row, at) for row, at in hits[:limit]],
                     "more": max(0, len(hits) - limit), "sources": [source for _, source in found]}), code

def render(data: Dict[str, Any]) -> str:
    lines = [data["message"]]
    for hit in data["hits"]:
        lines += ([f"{hit['source']} {hit['number']}: withheld, the row holds a secret"] if hit["withheld"] else
                  [f"{hit['source']} {hit['number']} {hit['date']} {hit['state']}", f"    {hit['excerpt']}"])
    lines += [f"{data['more']} more; --limit shows them"] if data["more"] else []
    for source in data["sources"]:
        lines.append("; ".join([f"source {source['source']}: {source['state']}, {'unknown' if source['rows'] is None else source['rows']} rows", *source["missing"]]))
    return "\n".join(lines)
