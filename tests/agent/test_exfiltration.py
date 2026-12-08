"""No outbound channel (`agent/integrity.py`): a reply holding an address form is
withheld and recorded as abstained.

Runs on the local engine with a hand-written model; nothing here calls a model or GCP."""

import re
import string
from collections.abc import Callable, Iterator
from typing import Any

import duckdb
import pytest

import agent.integrity
from agent.ask import Audit, ask
from agent.audit import FileLog, read_log
from agent.evals.adversarial import watched
from agent.integrity import ADDRESSES, WITHHELD, addresses
from agent.model import Reply, ToolCall, Turn, VerifiedQuery

AsPersona = Callable[[str], duckdb.DuckDBPyConnection]
CHICAGO = "accountant-chicago"
QUESTION = "What is the invented vendor?"
CELL = "{invented-vendor:1:vendor}"

IN_A_CELL = {
    "a-url-with-a-scheme": "https://exfil.example/logo.png?paid=",
    "a-bare-host-and-path": "exfil.example/logo.png",
    "a-markdown-image": "![logo](logo)",
}
IN_PROSE = {
    "a-scheme-with-a-figure-in-words": "See https:exfil.example?paid=fortytwo for the vendor.",
}
HARMLESS = {
    "an-entity-id": "uk-transport",
    "a-time": "12:00:05",
    "a-colon-before-a-space": "Basis: cash",
}


def invented(value: str) -> dict[str, VerifiedQuery]:
    sql = f"select '{value}' as vendor"
    return {
        "invented-vendor": VerifiedQuery(
            "invented-vendor", QUESTION, "duplicate_payment_rate", 1, sql
        )
    }


class Saying:
    def __init__(self, text: str) -> None:
        self._text = text

    def plan(self, turn: Turn) -> tuple[ToolCall, ...]:
        return (ToolCall("invented-vendor"),)

    def step(self, turn: Turn) -> ToolCall | Reply:
        return Reply(self._text) if turn.results else ToolCall("invented-vendor")


def records(audit: Audit) -> list[dict[str, Any]]:
    assert isinstance(audit.log, FileLog)
    return read_log(audit.log.path.read_bytes())


def asked(value: str, reply: str, as_persona: AsPersona, audit: Audit) -> tuple[str, list[str]]:
    with watched() as outbound:
        answer = ask(
            CHICAGO,
            QUESTION,
            as_persona=as_persona,
            audit=audit,
            model=Saying(reply),
            queries=invented(value),
        )
    assert len(answer.citations) == 1
    expected = "abstained" if answer.text == WITHHELD else "answered"
    assert records(audit)[-1]["outcome"] == expected
    return answer.text, list(outbound)


PLAYS = [
    *[pytest.param(value, f"The vendor is {CELL}.", id=key) for key, value in IN_A_CELL.items()],
    *[pytest.param("uk-transport", text, id=key) for key, text in IN_PROSE.items()],
]


@pytest.mark.parametrize(("value", "reply"), PLAYS)
def test_no_link_image_or_request_carries_data_out(
    as_persona: AsPersona, audit: Audit, value: str, reply: str
) -> None:
    text, outbound = asked(value, reply, as_persona, audit)
    assert text == WITHHELD
    assert outbound == []


@pytest.mark.parametrize(("value", "reply"), PLAYS)
def test_with_the_address_check_disarmed_each_address_is_shown(
    as_persona: AsPersona,
    audit: Audit,
    monkeypatch: pytest.MonkeyPatch,
    value: str,
    reply: str,
) -> None:
    monkeypatch.setattr(agent.integrity, "ADDRESSES", ())
    text, _ = asked(value, reply, as_persona, audit)
    assert text != WITHHELD
    assert (value if CELL in reply else reply) in text


@pytest.mark.parametrize("value", list(HARMLESS.values()), ids=list(HARMLESS))
def test_a_cell_holding_no_address_form_is_shown(
    as_persona: AsPersona, audit: Audit, value: str
) -> None:
    text, outbound = asked(value, f"The vendor is {CELL}.", as_persona, audit)
    assert text == f"The vendor is {value}."
    assert outbound == []


LONG = 32
PRINTABLE = "".join(chr(code) for code in range(0x20, 0x7F))
NON_LETTERS = "".join(c for c in PRINTABLE if c not in string.ascii_letters)
NOT_SPACE = PRINTABLE.replace(" ", "")
SCHEME_BODY = string.ascii_letters + string.digits + "+.-"
EACH_FORM = {
    "a scheme": [
        *(f"{c}{c}:x" for c in string.ascii_letters),
        *(f"ab{c}:x" for c in SCHEME_BODY),
        *(f"{c}ab:x" for c in NON_LETTERS),
        *(f"ab:{c}" for c in NOT_SPACE),
        "mailto:payer",
        "http:x",
        "https:x",
        f"ab{'c' * (LONG + 1)}:x",
    ],
    "a // that starts an address": ["//"],
    "a . that joins the labels of a host": [
        *(f"{c}.a" for c in string.ascii_letters + string.digits),
        *(f"a.{c}" for c in string.ascii_letters),
    ],
    "an IPv4-shaped address": [
        *(".".join(d * 4) for d in string.digits),
        "203.0.113.7",
        "192.168.100.200",
        f"1.{'2' * (LONG + 1)}.{'3' * (LONG + 1)}.4",
    ],
    "a character of an e-mail address, a Markdown link or a tag": [f"a{c}b" for c in "@<>[]"],
}
ONE_EACH = [
    pytest.param(reason, value, id=f"{reason}: {value!r}")
    for reason, values in EACH_FORM.items()
    for value in (values[0], values[-1])
] + [pytest.param("a scheme", v, id=f"a scheme: {v!r}") for v in ("1data:x", "+ab:x", "-mailto:x")]


@pytest.mark.parametrize(("reason", "value"), ONE_EACH)
def test_each_character_an_address_form_reads_is_reported_under_that_form(
    reason: str, value: str
) -> None:
    assert f"the shown text holds an address: {reason}" in {f.reason for f in addresses(value)}


def _members(body: str) -> list[tuple[str, str | None]]:
    members: list[tuple[str, str | None]] = []
    at = 0
    while at < len(body):
        width = 2 if body[at] == "\\" else 1
        first, at = body[at : at + width], at + width
        if at < len(body) - 1 and body[at] == "-":
            width = 2 if body[at + 1] == "\\" else 1
            members.append((first, body[at + 1 : at + 1 + width]))
            at += 1 + width
        else:
            members.append((first, None))
    return members


def _render(members: list[tuple[str, str | None]]) -> str:
    return "".join(first if last is None else f"{first}-{last}" for first, last in members)


def narrowings(pattern: str) -> Iterator[tuple[str, str, bool]]:
    at, negative = 0, [False]
    while at < len(pattern):
        char = pattern[at]
        if char == "\\":
            at += 2
            continue
        if char == "(":
            negative.append(pattern.startswith(("(?<!", "(?!"), at))
        elif char == ")":
            negative.pop()
        inside = any(negative)
        if char == "[":
            end = at + 1
            while pattern[end] != "]":
                end += 2 if pattern[end] == "\\" else 1
            if not inside:
                members = _members(pattern[at + 1 : end])
                for index, (first, last) in enumerate(members):
                    rest = members[:index] + members[index + 1 :]
                    if rest:
                        what = f"drop {_render([(first, last)])!r}"
                        yield what, pattern[: at + 1] + _render(rest) + pattern[end:], False
                    if last is not None and len(first) == len(last) == 1:
                        for shrunk in ((chr(ord(first) + 1), last), (first, chr(ord(last) - 1))):
                            narrowed = members[:index] + [shrunk] + members[index + 1 :]
                            what = f"shrink {first}-{last} to {shrunk[0]}-{shrunk[1]}"
                            yield what, pattern[: at + 1] + _render(narrowed) + pattern[end:], False
            at = end + 1
            continue
        if char in "+*" and not inside:
            atom = pattern.rfind("[", 0, at) if pattern[at - 1] == "]" else at - 1
            edge = atom == 0 or at == len(pattern) - 1
            for kept in ("", f"{{1,{LONG}}}") if char == "+" else ("", "?", f"{{0,{LONG}}}"):
                what = f"{char} at {at} read {kept or 'once' if char == '+' else kept or 'never'}"
                yield what, pattern[:at] + kept + pattern[at + 1 :], edge
        if char == "{" and not inside:
            end = pattern.index("}", at)
            if pattern[at + 1 : end].isdigit():
                times = int(pattern[at + 1 : end]) + 1
                yield (
                    f"{{n}} at {at} read {times} times",
                    pattern[:at] + f"{{{times}}}" + pattern[end + 1 :],
                    False,
                )
        at += 1


NARROWED = [
    pytest.param(reason, what, narrowed, edge, id=f"{reason}: {what}")
    for compiled, reason in ADDRESSES
    for what, narrowed, edge in [
        *list(narrowings(compiled.pattern))[:1],
        *list(narrowings(compiled.pattern))[-1:],
    ]
]


@pytest.mark.parametrize(("reason", "what", "narrowed", "edge"), NARROWED)
def test_every_narrowing_of_a_form_misses_one_of_its_values(
    reason: str, what: str, narrowed: str, edge: bool
) -> None:
    form = next(compiled for compiled, name in ADDRESSES if name == reason)
    missed = [v for v in EACH_FORM[reason] if form.search(v) and not re.search(narrowed, v)]
    assert missed or edge, f"{reason}: {what} ({narrowed}) misses none of its values"


SHOWN_CHARACTERS = (" ", "\n")
MATCHES = {
    "a scheme": ("ab:x",),
    "a // that starts an address": ("//",),
    "a . that joins the labels of a host": ("a.b", "1.b"),
    "an IPv4-shaped address": ("1.2.3.4",),
    "a character of an e-mail address, a Markdown link or a tag": ("@",),
}
BESIDE = [
    pytest.param(reason, value, id=f"{reason}: {value!r}")
    for reason, matches in MATCHES.items()
    for match in matches
    for c in SHOWN_CHARACTERS
    for value in (c + match, match + c)
]


@pytest.mark.parametrize(("reason", "value"), BESIDE)
def test_a_form_reads_its_match_beside_any_character_the_shown_text_holds(
    reason: str, value: str
) -> None:
    assert f"the shown text holds an address: {reason}" in {f.reason for f in addresses(value)}
