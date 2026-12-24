"""The reader of the City's contract originals, over invented pages and a scripted model."""

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import duckdb
import fsspec
import pytest

from ingest.bucket import Bucket
from ingest.chicago import options

CLAUSE = "5.4. Contract Extension Option The City may extend this Contract for two 12-month terms."
SAID = {
    "wording": "two 12-month terms",
    "options": [{"times": 2, "months": 12}, {"times": 1, "months": 24}],
    "bridge_days": [181],
    "until_new_award": True,
    "until_orders_finish": False,
    "no_limit": False,
    "page": 2,
}


class Claude:
    """Answers `said`, keeping what it was asked."""

    def __init__(self, said: dict[str, Any], stop_reason: str = "end_turn") -> None:
        self.said, self.stop_reason, self.asked = said, stop_reason, []
        self.messages = self

    def create(self, **request: Any) -> SimpleNamespace:
        self.asked.append(request["messages"][0]["content"])
        block = SimpleNamespace(type="text", text=json.dumps(self.said))
        return SimpleNamespace(content=[block], stop_reason=self.stop_reason)


def contracts(path: Path, *rows: tuple[str, ...]) -> Path:
    names = (
        "purchase_order_contract_number, revision_number, contract_type, vendor_name, end_date,"
        " approval_date, contract_pdf"
    )
    with duckdb.connect() as db:
        db.execute(f"create table t ({names.replace(',', ' varchar,')} varchar)")
        db.executemany("insert into t values (?, ?, ?, ?, ?, ?, ?)", rows)
        db.table("t").write_parquet(str(path))
    return path


def contract(number: str, vendor: str, last: str, kind: str = "COMMODITIES") -> list[Any]:
    approved = "2026-10-30T00:00:00.000"
    return [
        (number, "0", kind, vendor, "2025-01-31T00:00:00.000", approved, "http://city/v?a&id={1}"),
        (number, "1", kind, vendor, f"{last}T00:00:00.000", approved, ""),
    ]


def test_only_extended_running_contracts_are_read_and_a_hashed_vendors_link_never_is(
    tmp_path: Path,
) -> None:
    path = contracts(
        tmp_path / "contracts",
        *contract("clear", "EXAMPLE INC", "2027-01-31"),
        *contract("hashed", "person:ab12", "2027-01-31"),
        contract("mixed", "EXAMPLE INC", "2027-01-31")[0],
        contract("mixed", "person:ab12", "2027-01-31")[1],
        *contract("ended", "EXAMPLE INC", "2026-01-31"),
        *contract("unmoved", "EXAMPLE INC", "2025-01-31"),
        *contract("grant", "EXAMPLE INC", "2027-01-31", "DELEGATE AGENCY"),
    )
    assert options.in_scope(path) == [
        ("clear", "http://city/v?a&id={1}"),
        ("hashed", None),
        ("mixed", None),
    ]


def test_the_model_sees_the_pages_that_speak_of_an_extension_and_no_table_of_contents() -> None:
    contents = f"Contract Extension Option {'.' * 60} 48"
    assert list(options.telling_pages([contents, "Insurance", CLAUSE])) == [3]


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({}, (24, 181, False)),
        ({"options": [{"times": 1, "months": 60}, {"times": 1, "months": 36}]}, (36, 181, True)),
        ({"bridge_days": [181, 120]}, (24, 120, True)),
        ({"options": []}, (0, 181, False)),
        ({"options": [], "bridge_days": []}, (None, None, False)),
        ({"no_limit": True}, (None, None, False)),
    ],
    ids=["agree", "options-differ", "bridges-differ", "bridge-only", "nothing-stated", "no-limit"],
)
def test_code_multiplies_the_lengths_and_flags_those_that_disagree(
    change: dict[str, Any], expected: tuple[Any, ...]
) -> None:
    found = options.reading(SAID | change)
    assert (found["option_months"], found["bridge_days"], found["contradicts_itself"]) == expected


def serve(monkeypatch: pytest.MonkeyPatch, body: bytes) -> None:
    monkeypatch.setattr(options, "fetched", lambda entry, out, cap: out.write(body))


def test_a_read_contract_lands_facts_and_no_words_of_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(options, "page_texts", lambda _: ["Cover", CLAUSE])
    serve(monkeypatch, b"%PDF-1")
    claude = Claude(SAID)
    row = options.read("1", "http://city/v?a&id={1}", claude)
    assert CLAUSE in claude.asked[0] and "Cover" not in claude.asked[0]
    landed = tmp_path / options.NAME
    landed.write_bytes(options.parquet([row, options.read("2", None, claude)]))
    with duckdb.connect() as db:
        got = db.read_parquet(str(landed)).fetchall()
    sha = hashlib.sha256(b"%PDF-1").hexdigest()
    assert got[0] == ("1", 24, 181, 2, True, False, False, sha)
    assert got[1] == ("2", *[None] * 7)
    assert b"12-month" not in landed.read_bytes()


def test_a_page_that_is_no_pdf_is_not_read_and_a_cut_off_answer_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    serve(monkeypatch, b"<html>")
    assert options.read("1", "http://city/v?a&id={1}", None) == ("1", *[None] * 7)
    with pytest.raises(options.OptionsError, match="max_tokens"):
        options.ask(Claude(SAID, "max_tokens"), {1: CLAUSE})


def test_a_pdf_tool_sees_no_key_and_its_failure_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LEDGER_LAB_HASH_KEY", "invented")
    assert b"LEDGER_LAB" not in options._tool(b"", "env")
    with pytest.raises(options.OptionsError, match="false exit 1"):
        options._tool(b"", "false")


def test_a_rerun_reads_only_what_failed_and_lands_only_the_recorded_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bucket = Bucket(fsspec.filesystem("memory"), "options-landing")
    rows = [*contract("1", "A INC", "2027-01-31"), *contract("2", "B INC", "2027-01-31")]
    bucket.land_all({options.SOURCE: contracts(tmp_path / "c", *rows).read_bytes()})
    asked: list[str] = []

    def read(number: str, link: str | None, client: Any) -> tuple[Any, ...]:
        asked.append(number)
        if number == "2" and asked.count("2") == 1:
            raise options.FetchError("dropped")
        return (number, 24, 181, 2, True, False, False, "a" * 64)

    monkeypatch.setattr(options, "landing", lambda: bucket)
    monkeypatch.setattr(options, "client_from_config", lambda _: None)
    monkeypatch.setattr(options, "read", read)
    monkeypatch.setattr(options, "KEPT", tmp_path / "logs" / "kept.jsonl")
    with pytest.raises(SystemExit, match="contract 2: FetchError"):
        options.main()
    with pytest.raises(SystemExit, match="record this SHA-256"):
        options.main()
    assert sorted(asked) == ["1", "2", "2"]
    assert not bucket.exists(options.NAME)
    whole = options.parquet([read("1", None, None), read("2", None, None)])
    monkeypatch.setattr(options, "SHA256", hashlib.sha256(whole).hexdigest())
    options.main()
    assert bucket.read(options.NAME) == whole
