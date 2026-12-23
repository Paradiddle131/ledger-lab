"""A complaint counts once, a car has one name, and a recall counts only earlier complaints."""

import duckdb
import pytest
from conftest import landed_file

from tests.access.test_compile import LANDED_SOURCES
from tests.models.dbt_build import Build, built, query


def test_a_complaint_served_on_several_rows_is_one_complaint_with_its_parts(build: Build) -> None:
    assert query(build, "select count(*) from vehicle_complaints") == [(13,)]
    assert query(
        build,
        "select part_group from complaint_parts where complaint_id = '90000002' order by 1",
    ) == [("ELECTRICAL SYSTEM",), ("SERVICE BRAKES",)]


def test_complaints_and_recalls_of_tyres_and_child_seats_are_left_out(build: Build) -> None:
    for table in ("vehicle_complaints", "recalled_vehicles"):
        assert query(build, f"select count(*) from {table} where make = 'ACORN'") == [(0,)]  # noqa: S608
    assert query(build, "select count(*) from vehicle_recalls where recall_id like '%T%'") == [(0,)]


def test_the_spellings_of_one_car_are_one_name_and_a_plus_version_stays_apart(
    build: Build,
) -> None:
    names = "select distinct make, model from {} order by 1, 2"
    cars = [
        ("HARBOR", "TIDE"),
        ("NORTH-STAR", "E 300+"),
        ("NORTH-STAR", "E300"),
        ("RAM", "1500"),
    ]
    assert query(build, names.format("vehicle_complaints")) == cars
    assert set(query(build, names.format("recalled_vehicles"))) <= {*cars, ("FORD", "TRANSIT")}


def test_a_placeholder_day_or_model_year_is_null(build: Build) -> None:
    assert query(
        build,
        "select complaint_id, model_year, incident_on from vehicle_complaints"
        " where model_year is null or incident_on is null",
    ) == [("90000011", None, None)]


def test_a_recall_counts_only_earlier_complaints_on_its_make_model_year_and_part(
    build: Build,
) -> None:
    # Left out: one received later or that day, on the plus version, on another year.
    assert query(
        build, "select recall_id, complaints_before from vehicle_recalls order by recall_id"
    ) == [
        ("19V904000", None),
        ("22V791000", None),
        ("25V900000", 5),
        ("25V901000", 1),
        ("25V902000", 0),
        ("25V905000", 0),
    ]


def test_the_reported_harm_and_the_notices_orders_keep_their_meaning(build: Build) -> None:
    assert query(
        build,
        "select complaint_id, crash, fire, injuries, deaths from vehicle_complaints"
        " where crash or fire order by 1",
    ) == [("90000002", True, False, 1, 0), ("90000010", False, True, 0, 1)]
    assert query(build, "select recall_id from vehicle_recalls where do_not_drive") == [
        ("25V900000",)
    ]


SPELLED_ALIKE = """
    select r.campno, count(distinct c.odino)
    from read_parquet($1) as r
    inner join read_parquet($2) as c
        on
            r.maketxt = c.maketxt
            and r.modeltxt = c.modeltxt
            and r.yeartxt = c.yeartxt
            and split_part(r.compname, ':', 1) = split_part(c.compdesc, ':', 1)
    where
        r.rcltypecd = 'V' and c.prod_type = 'V' and r.yeartxt <> '9999' and c.ldate < r.rcdate
    group by 1
"""


@pytest.fixture(scope="module")
def landed_build(tmp_path_factory: pytest.TempPathFactory) -> Build:
    from ingest.fetch import landing_path

    for name in LANDED_SOURCES:
        landed_file(name)
    return built(tmp_path_factory.mktemp("dbt-landed"), "landed", landing_path().resolve())


@pytest.mark.landed
def test_the_landed_recalls_count_at_least_the_complaints_spelled_exactly_alike(
    landed_build: Build,
) -> None:
    complaints, recalls = (str(landed_file(f"nhtsa-{n}")) for n in ("complaints", "recalls"))
    with duckdb.connect() as con:
        alike = dict(con.execute(SPELLED_ALIKE, [recalls, complaints]).fetchall())
    counted = dict(query(landed_build, "select recall_id, complaints_before from vehicle_recalls"))
    assert alike and not {r for r, n in alike.items() if (counted[r] or 0) < n}
    [(recalls, preceded)] = query(
        landed_build,
        "select count(*), count(*) filter (where complaints_before >= 5) from vehicle_recalls"
        " where complaints_before is not null",
    )
    print(f"{preceded} of {recalls} recalls since 2025 followed 5 or more complaints")
    assert 0 < preceded < recalls
