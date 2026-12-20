"""Chicago's payroll lands with every employee's dataset id replaced by its keyed hash.

The ids and amounts are invented; the codes are the City's."""

import csv
import io
from pathlib import Path

import duckdb
import pytest

from ingest import StepError, fetch
from ingest.chicago.payroll import (
    APPROPRIATIONS,
    PAYROLL,
    appropriations_step,
    payroll_step,
)
from ingest.individuals import KEY_VARIABLE, NoHashKeyError, identifier_hasher

KEY = "k" * 32
POLICE = ["2025", "1", "F0100 - CORPORATE FUND", "D57 - Chicago Police Department"]
SALARY = ["A0005 - SALARIES AND WAGES - ON PAYROLL", "T9161 - POLICE OFFICER", "REGULAR SALARY"]


def served(columns: tuple[str, ...], *rows: list[str]) -> bytes:
    out = io.StringIO()
    writer = csv.writer(out, quoting=csv.QUOTE_ALL, lineterminator="\n")
    writer.writerows([columns, *rows])
    return out.getvalue().encode()


def landed(data: bytes, tmp_path: Path) -> list[tuple[str, ...]]:
    path = tmp_path / "landed"
    path.write_bytes(data)
    with duckdb.connect() as con:
        return con.execute("select * from read_parquet(?) order by all", [str(path)]).fetchall()


@pytest.fixture(autouse=True)
def key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(KEY_VARIABLE, KEY)


def test_each_employee_id_lands_as_its_keyed_hash_and_nowhere_in_clear(tmp_path: Path) -> None:
    raw = served(
        PAYROLL,
        [*POLICE, *SALARY, "INVENTED000001", "3900.00"],
        [*POLICE, *SALARY, "INVENTED000001", "-15.50"],
        [*POLICE, *SALARY, "INVENTED000002", "3925.00"],
    )
    data = payroll_step(raw)
    as_key = identifier_hasher({KEY_VARIABLE: KEY})
    assert landed(data, tmp_path) == sorted(
        [
            (*POLICE, *SALARY, as_key("INVENTED000001"), "-15.50"),
            (*POLICE, *SALARY, as_key("INVENTED000001"), "3900.00"),
            (*POLICE, *SALARY, as_key("INVENTED000002"), "3925.00"),
        ]
    )
    assert b"INVENTED000001" not in data and b"INVENTED000002" not in data


def test_the_payroll_is_refused_without_a_key_another_layout_or_a_blank_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(StepError, match="served columns differ"):
        payroll_step(served((*PAYROLL, "employee"), [*POLICE, *SALARY, "C02E", "1", "A NAME"]))
    with pytest.raises(StepError, match="no employee id"):
        payroll_step(served(PAYROLL, [*POLICE, *SALARY, "", "1.00"]))
    monkeypatch.delenv(KEY_VARIABLE)
    with pytest.raises(NoHashKeyError):
        payroll_step(served(PAYROLL, [*POLICE, *SALARY, "INVENTED000001", "1.00"]))


def test_the_appropriations_land_as_served_and_another_layout_is_refused(tmp_path: Path) -> None:
    line = ["LOCAL", "0100", "Corporate Fund", "57", "Chicago Police Department", "1005"]
    line += ["Chicago Police Department", "0005", "Salaries and Wages - on Payroll", "1403816719"]
    assert landed(appropriations_step(served(APPROPRIATIONS, line)), tmp_path) == [tuple(line)]
    with pytest.raises(StepError, match="served columns differ"):
        appropriations_step(served(APPROPRIATIONS[:-1], line[:-1]))


def test_the_payroll_is_held_in_memory_and_its_query_asks_for_no_name() -> None:
    entry = fetch.load_sources(fetch.SOURCES)["payroll-chicago"]
    assert entry["names_people"] is True
    asked = fetch.request_url(entry).params["$select"].split(",")
    assert tuple(asked) == PAYROLL
