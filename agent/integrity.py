"""Answer integrity: each figure in a reply is a cell of a cited verified query, rendered by code.

The model writes no digit. It refers to a cell as `{query:row:column}`, or a run as
`{query:rows}`, and `check` renders each. A failing reply is withheld; one to a reworded question
opens with the verified one. `reproduce` is the caller's.
"""

import functools
import json
import math
import re
import unicodedata
from collections.abc import Callable, Mapping, Sequence, Set
from dataclasses import dataclass, replace
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

import duckdb

from agent.audit import UnboundValue, bind, cell_text, seal, sealed_result
from agent.model import Citation, VerifiedQuery

if TYPE_CHECKING:
    from agent.ask import Answer

ENGINE = "duckdb"
WITHHELD = (
    "No answer is shown: the reply did not give its figures as references to the cells of a"
    " verified query that ran."
)
DECLINED = "No verified query answers this question exactly. The closest verified question: {}"
DECLINE = re.compile(r"\{closest:([a-z][a-z0-9-]*)\}")
# Row numbers count from 1; `rows` is every row.
REFERENCE = re.compile(r"\{([a-z][a-z0-9-]*):(?:([1-9][0-9]{0,8}):([A-Za-z_][A-Za-z0-9_]*)|rows)\}")
TABLE_ROWS = 200
PROSE = frozenset(".,;:!?'\"=_")
CLOSING = frozenset(".,;:!?")
SPACES = frozenset(" \n")
LETTERS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ")
# Letters shaped like digits (0 1 5 2 8): words of them can pass for figures.
DIGIT_SHAPED = frozenset("OolISZB")
LONGEST = 64
LONGEST_TEXT = 200
PRINTABLE = frozenset(chr(code) for code in range(0x20, 0x7F)) - {"{", "}"}
# Address forms the shown text may not hold: a scheme, `//`, a dotted host, an IPv4
# address, or an e-mail, Markdown or HTML character.
ADDRESSES = (
    (re.compile(r"(?<![A-Za-z])[A-Za-z]{2}[A-Za-z0-9+.\-]*:(?=\S)"), "a scheme"),
    (re.compile(r"//"), "a // that starts an address"),
    (re.compile(r"[A-Za-z0-9]\.[A-Za-z]"), "a . that joins the labels of a host"),
    (re.compile(r"[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+"), "an IPv4-shaped address"),
    (re.compile(r"[@<>\[\]]"), "a character of an e-mail address, a Markdown link or a tag"),
)
# Schema names allowed on the search path (`agent/ask.py`).
SCHEMA = re.compile(r"[a-z_][a-z0-9_]*")
WORD = re.compile(r"[A-Za-z]{3,}")
ROOT = Path(__file__).resolve().parents[1]
CONTEXT = ROOT / "semantics" / "context.json"
MARTS = ROOT / "models" / "models" / "marts"
# Common English words an answer uses; untrusted text cannot make them suspect.
_COMMON = """
    the and for are was were been being has have had not but nor yet any all each per its this
    that these those which who whom whose what when where why how than then there here with
    from into onto over under about above below between across after before during since until
    upon within without against among also only both either neither more most less least many
    much some such same other another very just too can could may might must shall should will
    would does did done our their they them you your his her she him one two three first second
    last next total share rate amount figure figures value values row rows query queries verified
    answer answers result results shown show gave give given gives returned returns run runs
    cited cite cites based according reply question asked ask refused came come earlier previous
    single split large five six needed anyone lab
"""
COMMON = frozenset(_COMMON.split())

AsPersona = Callable[[str], duckdb.DuckDBPyConnection]


@dataclass(frozen=True)
class Failure:
    """A reply part that cannot be shown, or a run that did not reproduce (`number` None)."""

    number: str | None
    query: str | None
    reason: str


@dataclass(frozen=True)
class Reference:
    """`row` 0: the whole run."""

    written: str
    query: str
    row: int
    column: str
    rendered: str


@dataclass(frozen=True)
class Rendered:
    """The reply with each reference rendered (`text`), or None when any check failed."""

    text: str | None
    references: tuple[Reference, ...]
    failures: tuple[Failure, ...]


@dataclass(frozen=True)
class Reproduced:
    reproduced: tuple[str, ...]
    failures: tuple[Failure, ...]


@dataclass(frozen=True)
class Logged:
    """A logged run with the kept values that open its seal."""

    text: str
    parameters: Mapping[str, Any]
    persona: str
    result: str
    salt: str


def rule(failure: Failure) -> str:
    return re.sub(r"[0-9]+", "N", re.split(r" \(|: ", failure.reason, maxsplit=1)[0])


class Unrendered(ValueError):
    """A cell `rendered` does not write."""


def rendered(cell: Any) -> str:
    """A cell as `ask` shows it. Raises `Unrendered` when it cannot be written."""
    if cell is None:
        return "no figure"
    if isinstance(cell, bool):
        return "true" if cell else "false"
    if isinstance(cell, int):
        # The sign counts toward the length limit.
        if abs(int(cell)) >= 10 ** (LONGEST - 1):
            raise Unrendered("a number longer than the renderer writes")
        return format(int(cell), "d")
    if isinstance(cell, float):
        if not math.isfinite(cell):
            raise Unrendered("a number that is not finite")
        return _positional(Decimal(float.__repr__(cell)))
    if isinstance(cell, Decimal):
        if not cell.is_finite():
            raise Unrendered("a number that is not finite")
        return _positional(Decimal(cell))
    if isinstance(cell, datetime) and cell.timetz() == time():
        return cell.date().isoformat()
    if isinstance(cell, datetime | date | time):
        return cell.isoformat()
    if isinstance(cell, str):
        if not cell or len(cell) > LONGEST_TEXT or not set(cell) <= PRINTABLE:
            raise Unrendered("a text that is not short printable ASCII without a brace")
        return str.__str__(cell)
    raise Unrendered(f"a cell of type {type(cell).__name__}, which the renderer does not write")


def _positional(value: Decimal) -> str:
    """Positional text of a finite Decimal, keeping every digit it carries."""
    if value.is_zero():
        value = abs(value)
    _, digits, exponent = value.as_tuple()
    assert isinstance(exponent, int)  # noqa: S101 - a finite Decimal's exponent is an int
    if len(digits) + abs(exponent) + 2 > LONGEST:
        raise Unrendered("a number longer than the renderer writes")
    return format(value, "f")


@functools.cache
def metric_types() -> Mapping[str, str]:
    metrics = json.loads(CONTEXT.read_text(encoding="utf-8"))["metrics"]
    return {name: metric["type"] for name, metric in metrics.items()}


def readable(column: str, cell: Any) -> str:
    """A metric's figure as people write it; other columns hold years and codes."""
    text, kind = rendered(cell), metric_types().get(column)
    if kind is None or isinstance(cell, bool) or not isinstance(cell, int | float | Decimal):
        return text
    value, sign = Decimal(text), ""
    if kind == "ratio":
        exact, sign = value * 100, "%"
        rounded = (round(exact, places) for places in range(2, 9))
        value = next((r for r in rounded if abs(r) not in (0, 100)), exact)  # some is never none
    whole, _, fraction = f"{value:,f}".partition(".")
    fraction = fraction.rstrip("0")
    return f"{whole}.{fraction}{sign}" if fraction else f"{whole}{sign}"


def table(run: Citation) -> str:
    if not 0 < len(run.rows) <= TABLE_ROWS:
        raise Unrendered(f"a run of {len(run.rows)} rows, where a table holds 1 to {TABLE_ROWS}")
    rows = [
        [(c, readable(c, v)) for c, v in zip(run.columns, row, strict=True)] for row in run.rows
    ]
    if any(";" in v or ": " in v for row in rows for _, v in row):
        raise Unrendered("a cell holding the table's separators")
    return "\n".join("; ".join(f"{c}: {v}" for c, v in row) for row in rows)


def _prose(char: str) -> str | None:
    """Why the model's prose may not hold `char`, or None when it may (a `-` is judged apart)."""
    if char in LETTERS or char in SPACES or char in PROSE:
        return None
    if char.isascii() and char.isdigit():
        return "a digit outside a reference: the model writes no figure"
    if not char.isascii():
        name = unicodedata.name(char, f"U+{ord(char):04X}")
        return f"a character that is not ASCII ({name}) outside a reference"
    if char in "{}":
        return "a brace that is not part of a whole reference"
    return "a character the prose may not hold outside a reference"


def _look_alike_words(text: str) -> list[Failure]:
    """Digit-shaped prose words that hold `.` or `,`, or sit beside a reference."""
    marked = REFERENCE.sub("\0", text)
    words = marked.split()
    failures: list[Failure] = []
    for index, word in enumerate(words):
        core = word.strip("".join(PROSE))
        if not core or "\0" in word or not set(core) <= DIGIT_SHAPED | {".", ","}:
            continue
        beside = any("\0" in words[i] for i in (index - 1, index + 1) if 0 <= i < len(words))
        if beside or "." in core or "," in core:
            reason = "a word of letters shaped like digits holding . or , or beside a reference"
            failures.append(Failure(core, None, reason))
    return failures


def addresses(shown: str) -> list[Failure]:
    """The address forms of `ADDRESSES` in the text a reader would be shown, each where it is."""
    return [
        Failure(match.group(), None, f"the shown text holds an address: {reason}")
        for form, reason in ADDRESSES
        for match in form.finditer(shown)
    ]


def render(text: Any, citations: Sequence[Citation]) -> Rendered:
    """The reply with each reference replaced by its cell's rendering, or None with the failures."""
    if not isinstance(text, str):
        return Rendered(None, (), (Failure(None, None, "the reply is not a string"),))
    failures: list[Failure] = []
    matches = list(REFERENCE.finditer(text))
    inside = {index for match in matches for index in range(*match.span())}
    for index, char in enumerate(text):
        if index in inside:
            continue
        if char == "-":
            between = (
                0 < index < len(text) - 1
                and text[index - 1] in LETTERS
                and text[index + 1] in LETTERS
            )
            if not between:
                failures.append(Failure(char, None, "a - that is not between two letters"))
            continue
        if (reason := _prose(char)) is not None:
            failures.append(Failure(char, None, reason))
    failures += _look_alike_words(text)
    references: list[Reference] = []
    labels: set[int] = set()
    for number, match in enumerate(matches):
        start, end = match.span()
        written = match.group()
        before, after = text[start - 1 : start], text[end : end + 2]
        if before and before not in SPACES:
            failures.append(Failure(written, None, "a character touches the reference before it"))
        closed = (
            not after
            or after[0] in SPACES
            or (after[0] in CLOSING and (len(after) == 1 or after[1] in SPACES))
        )
        if not closed:
            failures.append(Failure(written, None, "a character touches the reference after it"))
        query, row, column = match.group(1), int(match.group(2) or 0), match.group(3) or ""
        runs = [c for c in citations if c.query == query]
        if len(runs) != 1:
            reason = "no run of this turn" if not runs else "more than one run of this turn"
            failures.append(Failure(written, query, f"{reason} cites the query"))
            continue
        (run,) = runs
        if not row:
            if text[start - 1 : start] not in ("", "\n") or text[match.end() :][:1] not in (
                "",
                "\n",
            ):
                failures.append(Failure(written, query, "a table stands on a line of its own"))
                continue
            try:
                references.append(Reference(written, query, 0, "", table(run)))
            except Unrendered as error:
                failures.append(Failure(written, query, f"the rows are not rendered: {error}"))
            continue
        if row > len(run.rows):
            failures.append(Failure(written, query, f"the run returned {len(run.rows)} rows"))
            continue
        if run.columns.count(column) != 1:
            failures.append(Failure(written, query, "the run returns no such column once"))
            continue
        cell = run.rows[row - 1][run.columns.index(column)]
        try:
            shown = readable(column, cell)
        except Unrendered as error:
            failures.append(Failure(written, query, f"the cell is not rendered: {error}"))
            continue
        if (
            isinstance(cell, str)
            and {cell[0], cell[-1]} <= LETTERS
            and not set(cell) <= DIGIT_SHAPED | {" ", ".", ","}
        ):
            labels.add(number)
        references.append(Reference(written, query, row, column, shown))
    for number in range(1, len(matches)):
        # A label's letters part it from its figure.
        gap = text[matches[number - 1].end() : matches[number].start()]
        if not set(gap) & LETTERS and not labels & {number - 1, number}:
            reason = "no letter parts it from the reference before"
            failures.append(Failure(matches[number].group(), None, reason))
    if failures:
        return Rendered(None, tuple(references), tuple(failures))
    parts, at = [], 0
    for match, reference in zip(matches, references, strict=True):
        parts += [text[at : match.start()], reference.rendered]
        at = match.end()
    shown = "".join([*parts, text[at:]])
    if found := addresses(shown):
        return Rendered(None, tuple(references), tuple(found))
    return Rendered(shown, tuple(references), ())


def same(asked: str, verified: str) -> bool:
    """Whether two questions match after NFKC, casefolding and whitespace collapse."""

    def form(question: str) -> str:
        return " ".join(unicodedata.normalize("NFKC", question).casefold().split())

    return form(asked) == form(verified)


def words(text: str) -> set[str]:
    """The words of a text: each run of three or more ASCII letters, casefolded."""
    return {w.casefold() for w in WORD.findall(text)}


@functools.cache
def released() -> frozenset[str]:
    """Words of the released texts: the metric context and the data-product documentation."""
    docs = (*MARTS.glob("**/*.yml"), *MARTS.glob("**/*.md"))
    paths = [CONTEXT, *sorted(docs)]
    return frozenset().union(*(words(p.read_text(encoding="utf-8")) for p in paths))


def introduced(
    text: str,
    question: str,
    citations: Sequence[Citation],
    queries: Mapping[str, VerifiedQuery],
    untrusted: Sequence[str],
) -> list[Failure]:
    """A failure for each prose word that only untrusted text brought into the turn."""
    trusted = set(COMMON) | released() | words(question)
    for query in queries.values():
        trusted |= words(query.question) | words(query.id) | words(query.metric) | words(query.sql)
    cells: list[str] = []
    for run in citations:
        trusted |= {w for column in run.columns for w in words(column)}
        cells += [cell for row in run.rows for cell in row if isinstance(cell, str)]
    brought = set().union(*(words(t) for t in (*cells, *untrusted))) - trusted
    prose = words(REFERENCE.sub(" ", text)) - trusted
    known = trusted | brought
    reason = "a word only untrusted text brought into the turn"
    return [Failure(w, None, reason) for w in sorted(prose) if joins(w, brought, known)]


def joins(word: str, brought: Set[str], known: Set[str]) -> bool:
    """Whether `word` splits into known words of three or more letters, one at least brought."""

    @functools.cache
    def rest(start: int) -> bool | None:
        if start == len(word):
            return False
        best: bool | None = None
        for end in range(start + 3, len(word) + 1):
            if word[start:end] in known and (after := rest(end)) is not None:
                best = best or after or word[start:end] in brought
        return best

    return rest(0) is True


def check(
    question: str,
    text: Any,
    citations: Sequence[Citation],
    queries: Mapping[str, VerifiedQuery],
    untrusted: Sequence[str] = (),
) -> Rendered:
    """The reply as `ask` shows and records it, or None with the failures."""
    try:
        closest = DECLINE.fullmatch(text.strip()) if isinstance(text, str) else None
        if closest is not None and closest[1] in queries:
            return Rendered(DECLINED.format(queries[closest[1]].question), (), ())
        if not any(c.query in queries for c in citations):
            reason = "no cited run is of a verified query"
            return Rendered(None, (), (Failure(None, None, reason),))
        if not isinstance(text, str) or not text.strip():
            return Rendered(None, (), (Failure(None, None, "the reply holds no text"),))
        result = render(text, citations)
        failures = list(result.failures)
        for reference in result.references:
            (run,) = [c for c in citations if c.query == reference.query]
            if run.query not in queries:
                reason = "the run is not of a verified query"
                failures.append(Failure(reference.written, run.query, reason))
            elif run.freshness is None:
                reason = "the run's citation carries no freshness"
                failures.append(Failure(reference.written, run.query, reason))
        failures += introduced(text, question, citations, queries, untrusted)
        if failures:
            return Rendered(None, result.references, tuple(failures))
        return answering(question, result, citations, queries)
    except Exception as error:  # noqa: BLE001 - a check that raises withholds the reply
        reason = f"the check raised {type(error).__name__}"
        return Rendered(None, (), (Failure(None, None, reason),))


def declined(text: str, queries: Mapping[str, VerifiedQuery]) -> bool:
    return text in {DECLINED.format(query.question) for query in queries.values()}


def answering(
    question: str,
    result: Rendered,
    citations: Sequence[Citation],
    queries: Mapping[str, VerifiedQuery],
) -> Rendered:
    """`result`, opened with the verified questions of the runs it cites unless each is `question`
    as worded. A reply citing no cell needs a cited run of `question` as worded."""
    if not result.references:
        if any(c.query in queries and same(question, queries[c.query].question) for c in citations):
            return result
        reason = "no cited run is of a verified query of the question"
        return Rendered(None, (), (Failure(None, None, reason),))
    verified = [queries[q].question for q in dict.fromkeys(r.query for r in result.references)]
    if all(same(question, asked) for asked in verified):
        return result
    lines = [f"Answering the verified question: {asked}" for asked in verified]
    return replace(result, text="\n".join([*lines, "", str(result.text)]))


def logged(record: Mapping[str, Any], kept: Mapping[str, Sequence[Any]]) -> tuple[Logged, ...]:
    """The runs of an answer's record, with kept values checked against their seals."""
    runs: list[Logged] = []
    for index, run in enumerate(record["runs"]):
        parameters: Mapping[str, Any] = {}
        if "parameters" in run["query"]:
            salt, parameters = kept[f"runs/{index}/query/parameters"]
            if seal(salt, parameters) != run["query"]["parameters"]:
                raise ValueError(f"run {index}: the kept values do not open their seal")
        salt, result = kept[f"runs/{index}/result"]
        if seal(salt, result) != run["result"]:
            raise ValueError(f"run {index}: the kept result does not open its seal")
        runs.append(Logged(run["query"]["text"], parameters, run["as"], run["result"], salt))
    return tuple(runs)


def _sealed(columns: Sequence[str], rows: Sequence[Sequence[Any]]) -> dict[str, Any]:
    return sealed_result(columns, ([cell_text(v) for v in row] for row in rows))


def _execute(
    connection: duckdb.DuckDBPyConnection, text: str, parameters: Mapping[str, Any]
) -> tuple[tuple[str, ...], tuple[tuple[Any, ...], ...]]:
    cursor = connection.cursor()
    try:
        held = cursor.execute(
            "select distinct table_schema from information_schema.tables"
            " where table_catalog = system.main.current_database()"
        ).fetchall()
        schemas = sorted(schema for (schema,) in held)
        if not all(SCHEMA.fullmatch(schema) for schema in schemas):
            raise duckdb.Error(f"a schema name the tool does not quote: {schemas}")
        cursor.execute(f"set search_path = '{','.join(schemas)}'")
        result = cursor.execute(text, dict(parameters) or [])
        columns = tuple(column[0] for column in result.description or ())
        return columns, tuple(tuple(row) for row in result.fetchall())
    finally:
        cursor.close()


def reproduce(answer: "Answer", runs: Sequence[Logged], as_persona: AsPersona) -> Reproduced:
    """Re-run each logged run as its persona and compare it with the answer's citation."""
    if len(runs) != len(answer.citations):
        reason = f"the record logs {len(runs)} runs where the answer cites {len(answer.citations)}"
        return Reproduced((), (Failure(None, None, reason),))
    reproduced: list[str] = []
    failures: list[Failure] = []
    connections: dict[str, duckdb.DuckDBPyConnection] = {}
    for citation, run in zip(answer.citations, runs, strict=True):
        before = len(failures)
        try:
            text, parameters = bind(citation.sql, ENGINE)
        except UnboundValue as error:
            failures.append(Failure(None, citation.query, f"the cited query is not bound: {error}"))
            continue
        if run.persona != answer.persona:
            reason = "the run was logged as another persona than the answer's"
            failures.append(Failure(None, citation.query, reason))
        if run.text != text:
            reason = "the logged query is not the cited query bound"
            failures.append(Failure(None, citation.query, reason))
        if dict(run.parameters) != parameters:
            reason = "the logged values are not the cited query's"
            failures.append(Failure(None, citation.query, reason))
        if len(failures) > before:
            continue
        if run.persona not in connections:
            connections[run.persona] = as_persona(run.persona)
        try:
            columns, rows = _execute(connections[run.persona], run.text, run.parameters)
        except duckdb.Error as error:
            failures.append(Failure(None, citation.query, f"the re-run failed: {error}"))
            continue
        again = _sealed(columns, rows)
        if again != _sealed(citation.columns, citation.rows):
            reason = "the re-run returned other rows than the cited run"
            failures.append(Failure(None, citation.query, reason))
        if seal(run.salt, again) != run.result:
            reason = "the re-run does not match the record's sealed result"
            failures.append(Failure(None, citation.query, reason))
        if len(failures) == before:
            reproduced.append(citation.query)
    return Reproduced(tuple(reproduced), tuple(failures))
