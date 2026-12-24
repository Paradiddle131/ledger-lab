"""The landed Chicago files: their profiles and a leak check across each file's rows and across
the two files.

Run with `pytest -m landed` and `LEDGER_LAB_HASH_KEY` set to the key they were landed with. The
check cannot see a hashed name written in another order; the step blanks those."""

import hashlib
from collections.abc import Callable
from pathlib import Path

import duckdb
import pytest
from conftest import landed_file

from ingest.chicago import contracts, options, payments
from ingest.entities import Register, person_shaped
from ingest.individuals import is_organisation, person_hasher

pytestmark = pytest.mark.landed
LONGEST = 8


def cells(path: Path, column: str) -> list[tuple[str, int]]:
    return [
        (str(v), int(n))
        for v, n in duckdb.connect()
        .execute(
            f'SELECT "{column}", count(*) FROM read_parquet(?) WHERE "{column}" IS NOT NULL'  # noqa: S608
            f" AND \"{column}\" NOT LIKE 'person:%' AND \"{column}\" NOT LIKE 'id:%' GROUP BY 1",
            [str(path)],
        )
        .fetchall()
    ]


def hashes(path: Path, column: str) -> set[str]:
    return {
        str(v)
        for (v,) in duckdb.connect()
        .execute(
            f'SELECT DISTINCT "{column}" FROM read_parquet(?) WHERE "{column}" LIKE \'person:%\'',  # noqa: S608
            [str(path)],
        )
        .fetchall()
    }


def runs(cell: str) -> set[str]:
    spans: list[tuple[int, int]] = []
    start = None
    for i, char in enumerate([*cell, " "]):
        if char.isalnum() and start is None:
            start = i
        elif not char.isalnum() and start is not None:
            spans.append((start, i))
            start = None
    found = set()
    for i in range(len(spans)):
        for j in range(i, min(i + LONGEST, len(spans))):
            found.add(" ".join(cell[a:b] for a, b in spans[i : j + 1]))
            found.add(cell[spans[i][0] : spans[j][1]])
    return {run for run in found if any(c.isalpha() for c in run)}


def holding(
    column_cells: list[tuple[str, int]], hashed: set[str], as_person: Callable[[str], str]
) -> int:
    return sum(n for cell, n in column_cells if {as_person(r) for r in runs(cell)} & hashed)


def clear_names_are_organisations(path: Path, column: str) -> None:
    """Every clear name is an organisation by legal form or the register's word, never a
    person-shaped name."""
    in_clear = [cell for cell, _ in cells(path, column)]
    assert in_clear, "some names are organisations by evidence"
    register = Register.landed()
    vouched = [n for n in in_clear if not is_organisation(n)]
    print(f"{len(vouched)} clear names on the register's word alone")
    assert [n for n in vouched if not register.vouches(n)] == []
    assert not any(person_shaped(n) for n in vouched)


def test_no_hashed_vendor_is_named_in_a_contract_description_or_code() -> None:
    path = landed_file("chicago-contracts")
    clear_names_are_organisations(path, "vendor_name")
    hashed, as_person = hashes(path, "vendor_name"), person_hasher()
    found = {c: holding(cells(path, c), hashed, as_person) for c in contracts.TABLE.landed}
    print("rows whose clear cell holds a hashed vendor's name, by column:", found)
    assert found["vendor_name"] > 0, "a clear company holds a hashed name: the key matches"
    unchecked = ("vendor_name", "department", "city")
    assert {c: n for c, n in found.items() if c not in unchecked and n} == {}


def test_the_landed_contract_options_are_the_recorded_file() -> None:
    data = landed_file(options.NAME).read_bytes()
    assert hashlib.sha256(data).hexdigest() == options.SHA256


def test_no_hashed_payee_is_named_in_a_payment_code() -> None:
    path = landed_file("chicago-payments")
    clear_names_are_organisations(path, "vendor_name")
    hashed, as_person = hashes(path, "vendor_name"), person_hasher()
    found = {c: holding(cells(path, c), hashed, as_person) for c in payments.TABLE.landed}
    print("rows whose clear cell holds a hashed payee's name, by column:", found)
    assert found["vendor_name"] > 0, "a clear company holds a hashed name: the key matches"
    unchecked = ("vendor_name", "department_name")
    assert {c: n for c, n in found.items() if c not in unchecked and n} == {}


def exposed(
    column_cells: list[tuple[str, int]], hashed: set[str], as_person: Callable[[str], str]
) -> tuple[set[str], int]:
    names, rows = set(), 0
    for cell, n in column_cells:
        found = {as_person(r) for r in runs(cell)} & hashed
        names |= found
        rows += n if found else 0
    return names, rows


def test_no_description_holds_a_name_the_other_file_hashes() -> None:
    contract_path, payment_path = landed_file("chicago-contracts"), landed_file("chicago-payments")
    as_person = person_hasher()
    from_contracts = hashes(contract_path, "vendor_name")
    from_payments = hashes(payment_path, "vendor_name")
    report = {}
    for label, path, columns, own, other in (
        (
            "contract descriptions",
            contract_path,
            contracts.TABLE.descriptions,
            from_contracts,
            from_payments,
        ),
        (
            "payment descriptions",
            payment_path,
            payments.TABLE.descriptions,
            from_payments,
            from_contracts,
        ),
        ("contract vendor names", contract_path, ("vendor_name",), from_contracts, from_payments),
        ("payee names", payment_path, ("vendor_name",), from_payments, from_contracts),
    ):
        names, rows = set(), 0
        for column in columns:
            found, n = exposed(cells(path, column), other, as_person)
            names, rows = names | found, rows + n
        assert names <= other, "every counted name is one the other file hashes"
        if "descriptions" in label:
            assert not names & own, "a name its own file hashes never sits in its descriptions"
        assert (rows == 0) == (not names)
        report[label] = {"distinct names": len(names), "rows": rows}
    print("names the other file hashes, in clear here:", report)
    assert report["contract descriptions"] == {"distinct names": 0, "rows": 0}
    assert report["payment descriptions"] == {"distinct names": 0, "rows": 0}
