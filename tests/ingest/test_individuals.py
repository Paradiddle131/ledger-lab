"""A vendor or payee who is a person leaves ingest only as a keyed hash.

Every name here is invented. The key is built in the test, never read from a file.
"""

import hashlib
import hmac
import re

import pytest

from ingest.individuals import (
    KEY_VARIABLE,
    NoHashKeyError,
    introduces_a_person,
    is_organisation,
    pseudonymiser,
)

KEY = "k" * 32
ENV = {KEY_VARIABLE: KEY}
HASHED = re.compile(r"^person:[0-9a-f]{64}$")


@pytest.mark.parametrize(
    "name",
    [
        "Acme Widgets Ltd",
        "Voorbeeld Holding B.V.",
        "Acme, Inc.",
        # A company named after a person is still a separate legal person.
        "Jane Doe Ltd",
    ],
)
def test_a_legal_form_marks_an_organisation(name: str) -> None:
    assert is_organisation(name)


@pytest.mark.parametrize(
    "name",
    [
        "Jane Doe",
        "Doe, J.",
        # One word before `bv` or `nv` is not enough evidence of a company.
        "ROE BV",
        "Voorbeeld, N.V.",
    ],
)
def test_a_name_of_a_person_is_a_person(name: str) -> None:
    assert not is_organisation(name)


@pytest.mark.parametrize(
    "name",
    [
        # A trading-as part names the person behind the trade.
        "Jane Doe t/a Doe Plumbing",
        # Estates, executors and trusts are about people.
        "Estate of Jane Doe",
        "Trustees of the Doe Family Trust",
    ],
)
def test_a_person_marker_wins_over_a_legal_form(name: str) -> None:
    assert not is_organisation(name)


@pytest.mark.parametrize(
    "name",
    [
        # No legal form, so unsure, so a person: these may be sole traders.
        "Doe Plumbing Services",
        "Doe & Co",
        "",
    ],
)
def test_an_unsure_name_counts_as_a_person(name: str) -> None:
    assert not is_organisation(name)


@pytest.mark.parametrize(
    "name",
    [
        # A person joined to a company: settlement payees, care-of and listed parties.
        "JANE DOE & ROE LAW GROUP LLC",
        "Jane Doe, Acme Ltd",
        "Jane Doe c/o Roe Solicitors LLP",
        # Estates, executors, trustees and trusts before the form.
        "Jane Doe Estate Ltd",
        # A title or a role on someone's behalf before the form.
        "Mrs Jane Doe Ltd",
        # The same joins after a leading Dutch form.
        "Stichting Doe & Roe",
    ],
)
def test_a_second_party_before_the_legal_form_counts_as_a_person(name: str) -> None:
    assert not is_organisation(name)
    assert HASHED.match(pseudonymiser(ENV)(name) or ""), name


@pytest.mark.parametrize("name", ["Doe & Roe Ltd", "Acme (UK) Ltd"])
def test_a_joined_company_is_hashed_unless_the_register_knows_it(name: str) -> None:
    assert not is_organisation(name)
    assert is_organisation(name, {name})


def test_a_register_match_marks_an_organisation() -> None:
    register = {"Gemeente Voorbeeldstad"}
    assert is_organisation("GEMEENTE  VOORBEELDSTAD", register)
    assert not is_organisation("Gemeente Voorbeeldstad Noord", register)


def test_a_person_marker_wins_over_a_register_match() -> None:
    assert not is_organisation("Jane Doe t/a Acme Ltd", {"Jane Doe t/a Acme Ltd"})


def test_a_person_is_replaced_by_a_hash_that_does_not_leak_the_name() -> None:
    hide = pseudonymiser(ENV)
    short = hide("Jane Doe") or ""
    long = hide("Bartholomew Alexander Voorbeeld-Example") or ""
    for hashed in (short, long):
        assert HASHED.match(hashed)
    assert len(short) == len(long)
    assert "jane" not in short.casefold()


def test_the_hash_is_hmac_sha256_of_the_normalised_name() -> None:
    expected = hmac.new(KEY.encode(), b"jane doe", hashlib.sha256).hexdigest()
    assert pseudonymiser(ENV)("Jane Doe") == f"person:{expected}"


def test_only_organisations_leave_in_clear() -> None:
    payees = {
        "Acme Widgets Ltd": "organisation",
        "Voorbeeld Holding B.V.": "organisation",
        "Acme, Inc.": "organisation",
        "Gemeente Voorbeeldstad": "person",
        "DR JANE DOE": "person",
        "Doe, J.": "person",
        "Jane Doe t/a Doe Plumbing Ltd": "person",
        "Estate of Richard Roe": "person",
        "Doe Plumbing Services": "person",
        "JANE DOE & ROE LAW GROUP LLC": "person",
        "Jane Doe c/o Roe Solicitors LLP": "person",
        "DOE N.V.": "person",
    }
    hide = pseudonymiser(ENV)
    hashes = set()
    for name, kind in payees.items():
        out = hide(name)
        if kind == "organisation":
            assert out == name
        else:
            assert HASHED.match(out or ""), name
            hashes.add(out)
    assert len(hashes) == list(payees.values()).count("person"), "two people share a hash"
    with pytest.raises(NoHashKeyError):
        pseudonymiser({})


@pytest.mark.parametrize("spelling", ["JANE DOE", "Jane Doe", "Jane Doe."])
def test_trivial_spellings_give_the_same_hash(spelling: str) -> None:
    hide = pseudonymiser(ENV)
    assert hide(spelling) == hide("Jane Doe")


def test_curly_and_straight_quotes_give_the_same_hash() -> None:
    hide = pseudonymiser(ENV)
    assert hide("Jane O’Doe") == hide("Jane O'Doe") == hide("Jane O‘Doe")
    assert hide("Jane “JJ” Doe") == hide('Jane "JJ" Doe')


@pytest.mark.parametrize("missing", [None, " . "])
def test_a_missing_payee_stays_missing(missing: str | None) -> None:
    assert pseudonymiser(ENV)(missing) is None


def test_another_key_or_person_gives_another_hash() -> None:
    hide = pseudonymiser(ENV)
    assert hide("Jane Doe") != pseudonymiser({KEY_VARIABLE: "q" * 32})("Jane Doe")
    assert hide("Jane Doe") != hide("Richard Roe")


@pytest.mark.parametrize("env", [{}, {KEY_VARIABLE: "   "}])
def test_without_the_key_it_refuses_before_reading_a_name(env: dict[str, str]) -> None:
    with pytest.raises(NoHashKeyError, match=KEY_VARIABLE):
        pseudonymiser(env)


def test_a_short_key_is_refused() -> None:
    with pytest.raises(NoHashKeyError) as refused:
        pseudonymiser({KEY_VARIABLE: "short-key-value"})
    assert "short-key-value" not in str(refused.value)


def test_the_key_comes_from_the_process_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(KEY_VARIABLE, raising=False)
    with pytest.raises(NoHashKeyError):
        pseudonymiser()
    monkeypatch.setenv(KEY_VARIABLE, KEY)
    assert pseudonymiser()("Jane Doe") == pseudonymiser(ENV)("Jane Doe")


@pytest.mark.parametrize(
    "text",
    [
        "Estate of Jane Doe",
        "Jane Doe T/A Doe Taxis",
        "Jane Doe aka Janie Doe",
    ],
)
def test_free_text_that_introduces_a_person_is_found(text: str) -> None:
    assert introduces_a_person(text)


@pytest.mark.parametrize(
    "text",
    [
        "Office estate rent",
        "TAS support contract",
        "Example Holdings Ltd T/A Example Buses",
    ],
)
def test_a_marker_word_that_introduces_no_one_is_not_found(text: str) -> None:
    assert not introduces_a_person(text)
