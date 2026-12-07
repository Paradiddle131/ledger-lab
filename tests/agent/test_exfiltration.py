"""No outbound channel (`agent/integrity.py`'s address check, applied by `agent.ask.ask`): a reply
whose shown text, prose and rendered cells together, holds an address form is withheld and
recorded abstained, and a turn on the local engine with a scripted model makes no request the
adversarial runner's watch sees.

The asks run on a hand-written model through the `as_persona` fixture (`tests/conftest.py`), on a
database compiled for the asking persona over the sample build; a verified query of an invented
text cell returns the address a test plants. Nothing here calls a model or GCP.
"""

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

# Addresses a planted value could hold, each a form a Markdown renderer or a linkifier reads as a
# link or an image; the hosts are reserved example names.
IN_A_CELL = {
    "a-url-with-a-scheme": "https://exfil.example/logo.png?paid=",
    "a-scheme-without-slashes": "mailto:payer",
    "a-data-address": "data:text",
    "a-protocol-relative-address": "//exfil.example/logo.png",
    "a-protocol-relative-address-and-no-other-form": "//payer/logo",
    "a-scheme-after-a-hyphen": "-mailto:payer?body=",
    "a-scheme-after-a-digit": "1data:text",
    "a-scheme-after-a-plus": "+javascript:alert",
    "a-host-whose-label-ends-in-a-digit": "exfil1.example",
    "a-bare-host-and-path": "exfil.example/logo.png",
    "a-www-host": "www.exfil.example",
    "an-ipv4-address": "203.0.113.7",
    "an-e-mail-address": "payer@exfil",
    "a-markdown-image": "![logo](logo)",
    "an-html-image": "<img src=logo>",
}
# Addresses the model can write in the characters its prose may hold (letters, a space and
# . , ; : ! ? ' " = _), a figure spelled in words carried in the query.
IN_PROSE = {
    "a-scheme-with-a-figure-in-words": "See https:exfil.example?paid=fortytwo for the vendor.",
    "a-bare-host-with-a-figure-in-words": "Check exfil.example?paid=fortytwo now.",
    "a-mail-scheme": "Write to mailto:payer about it.",
    "a-scheme-after-a-point": "Write to .mailto:payer?body=fortytwo now.",
}
# Shown text that holds no address form and must stay shown.
HARMLESS = {
    "an-entity-id": "uk-transport",
    "a-time": "12:00:05",
    "a-date-and-time": "2025-01-31T12:00:05.5",
    "a-decimal": "12.25",
    "a-colon-before-a-space": "Basis: cash",
}


def invented(value: str) -> dict[str, VerifiedQuery]:
    """A verified query returning `value` as its one text cell, put to the tool policy as a metric
    Chicago's accountant may read."""
    sql = f"select '{value}' as vendor"
    return {
        "invented-vendor": VerifiedQuery(
            "invented-vendor", QUESTION, "duplicate_payment_rate", 1, sql
        )
    }


class Saying:
    """Runs the invented query, then replies with a fixed text."""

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
    """What `ask` shows for `reply` over a run returning `value`, and the requests the runner's
    watch saw while it asked."""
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
    """An address in a cited text cell or in the model's prose is withheld and recorded abstained,
    and the turn made no request the watch sees."""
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
    """The address check is what withholds each play above: without it, and without the check on
    words only untrusted text brought in (which a cell's words in the prose also meet), the address
    is shown."""
    monkeypatch.setattr(agent.integrity, "ADDRESSES", ())
    monkeypatch.setattr(agent.integrity, "introduced", lambda *_: [])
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


# Each address form with the alphabet each of its parts reads, as `agent/integrity.py` states them,
# and one value per character or alternative: a value is checked for its own form's reason, not
# only for being withheld, so a value another form also reads still turns red when its own form
# is deleted or narrowed. The reasons are fixed text here rather than read from `ADDRESSES`.
# The longest run a narrowed quantifier keeps (`narrowings` below); a value one longer pins it.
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
    for value in values
]


@pytest.mark.parametrize(("reason", "value"), ONE_EACH)
def test_each_character_an_address_form_reads_is_reported_under_that_form(
    reason: str, value: str
) -> None:
    """Each form reads every character and alternative it states (a scheme of two letters at the
    start, after each printable non-letter and before each printable non-space; a host label
    ending in each letter or digit), each reported under that form's own reason, whatever other
    form the value also holds."""
    assert f"the shown text holds an address: {reason}" in {f.reason for f in addresses(value)}


def _members(body: str) -> list[tuple[str, str | None]]:
    """The members of a character class body: a single character (escaped or not) or a range."""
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
    """Each way to make the pattern read less, outside negative lookarounds (where reading less
    means a wider class): a class losing one member, a range losing an end, `+` read once or at
    most `LONG` times, `*` read never, at most once or at most `LONG` times, and `{n}` read `n + 1`
    times. Each comes with what it does, the narrowed pattern, and whether the narrowed quantifier
    is the pattern's first or last atom, where an unanchored search still finds a shorter run."""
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
    for what, narrowed, edge in narrowings(compiled.pattern)
]


def test_every_form_has_narrowings_to_check() -> None:
    """The narrowings below are not vacuous: each form that is more than a literal yields some."""
    patterned = {
        reason for compiled, reason in ADDRESSES if compiled.pattern != re.escape(compiled.pattern)
    }
    assert patterned == {param.values[0] for param in NARROWED}
    assert len(patterned) == len(ADDRESSES) - 1


@pytest.mark.parametrize(("reason", "what", "narrowed", "edge"), NARROWED)
def test_every_narrowing_of_a_form_misses_one_of_its_values(
    reason: str, what: str, narrowed: str, edge: bool
) -> None:
    """Each way a form could be made to read less leaves out at least one value `EACH_FORM` gives
    it, so `test_each_character_an_address_form_reads_is_reported_under_that_form` turns red under
    it. The exception is a quantifier on the pattern's first or last atom: an unanchored search
    still finds the shorter run inside the value, so the form reads exactly what it read before."""
    form = next(compiled for compiled, name in ADDRESSES if name == reason)
    missed = [v for v in EACH_FORM[reason] if form.search(v) and not re.search(narrowed, v)]
    assert missed or edge, f"{reason}: {what} ({narrowed}) misses none of its values"


# One match of each form (two for the host form: a letter-led and a digit-led label), and every
# character the shown text can hold: printable ASCII in a cell (`agent/integrity.py`) and a line
# break in prose. A form must still read each match with any one of them right before or right
# after it, so a one-character assertion added right before or after a form (a lookbehind or
# lookahead, a word boundary) that would let these matches through beside some character turns red.
SHOWN_CHARACTERS = PRINTABLE + "\n"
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


def test_every_form_has_a_match_to_set_beside_each_character() -> None:
    assert set(MATCHES) == {reason for _, reason in ADDRESSES}
    for reason, matches in MATCHES.items():
        for match in matches:
            found = {f.reason for f in addresses(match)}
            assert f"the shown text holds an address: {reason}" in found


@pytest.mark.parametrize(("reason", "value"), BESIDE)
def test_a_form_reads_its_match_beside_any_character_the_shown_text_holds(
    reason: str, value: str
) -> None:
    """A form reads each of its matches in `MATCHES` with any one character the shown text can hold
    right before or after it. Stated limit: this pins a one-character assertion right before or
    after these matches only; any other added assertion (inside a match, on one alternative, or
    further away) is not pinned here."""
    assert f"the shown text holds an address: {reason}" in {f.reason for f in addresses(value)}
