"""The placement check (`tests/models/bigquery_placement.py`) over a stub listing."""

import json

import pytest

from tests.models import bigquery_placement

REAL = {
    "payments": ["payments", "payments_masked", "chicago_contract_reconciliation"],
    "group_totals": ["group_totals", "group_totals_left_out"],
}


def listing(monkeypatch: pytest.MonkeyPatch, tables: dict[str, list[str]]) -> None:
    monkeypatch.setenv("LEDGER_LAB_GCP_PROJECT", "the-lab")
    monkeypatch.setenv("LEDGER_LAB_BQ_LOCATION", "us-central1")
    monkeypatch.delenv("GCP_PROJECT", raising=False)

    def bq(_project: str, _where: str, *command: str) -> str:
        return json.dumps([{"tableReference": {"tableId": t}} for t in tables.get(command[-1], [])])

    monkeypatch.setattr(bigquery_placement, "bq", bq)


def test_the_real_layout_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    listing(monkeypatch, REAL)
    assert bigquery_placement.main() == 0


@pytest.mark.parametrize("dataset", ["payments", "group_totals"])
def test_a_table_nothing_routed_to_a_product_dataset_fails_naming_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], dataset: str
) -> None:
    listing(monkeypatch, REAL | {dataset: [*REAL[dataset], "stg_vendors"]})
    assert bigquery_placement.main() == 1
    assert f"{dataset}.stg_vendors: in a product's dataset" in capsys.readouterr().err
