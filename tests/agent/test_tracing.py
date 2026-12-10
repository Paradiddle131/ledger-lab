"""Tracing (`agent/tracing.py`) offline, through an in-memory exporter; the live Langfuse test is
in `tests/platform/test_tracing_stack.py`."""

import json
from collections.abc import Callable, Iterator
from typing import Any

import duckdb
import httpx
import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from agent import tracing
from agent.ask import Audit, ask

SETTINGS = {
    tracing.URL: "http://127.0.0.1:1",
    tracing.PUBLIC_KEY: "public",
    tracing.SECRET_KEY: "secret",  # pragma: allowlist secret
}
QUESTION = (
    "Counting every row, dated or not, what share of the City of Chicago's served payment rows"
    " repeat another served row?"
)
# A name a person could carry, planted in a second question.
PLANTED = "Jordan Example-Person"


@pytest.fixture
def spans(monkeypatch: pytest.MonkeyPatch) -> Iterator[InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(
        tracing, "_providers", {("http://127.0.0.1:1", "public", "secret"): provider}
    )
    for name, value in SETTINGS.items():
        monkeypatch.setenv(name, value)
    yield exporter
    provider.shutdown()


def test_tracing_is_off_without_settings_and_refused_with_some(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert tracing.provider({}) is None
    for name in SETTINGS:
        partial = {k: v for k, v in SETTINGS.items() if k != name}
        with pytest.raises(ValueError, match="or none"):
            tracing.provider(partial)


def test_a_turn_is_one_span_holding_its_audit_records_clear_fields(
    spans: InMemorySpanExporter,
    as_persona: Callable[[str], duckdb.DuckDBPyConnection],
    audit: Audit,
) -> None:
    answer = ask("accountant-chicago", QUESTION, as_persona=as_persona, audit=audit)
    planted = f"{QUESTION} I am {PLANTED}."
    ask("accountant-chicago", planted, as_persona=as_persona, audit=audit)
    answered, abstained = spans.get_finished_spans()
    attributes: dict[str, Any] = dict(answered.attributes or {})
    assert (attributes["ledger_lab.outcome"], attributes["ledger_lab.runs"]) == ("answered", 1)
    assert attributes["ledger_lab.metrics"] == ("duplicate_payment_rate@1",)
    assert dict(abstained.attributes or {})["ledger_lab.audit.seq"] == 1
    shown = " ".join(
        json.dumps(dict(s.attributes or {}), default=list) for s in (answered, abstained)
    )
    for value in (PLANTED, QUESTION, answer.text, *map(str, answer.citations[0].rows[0])):
        assert value not in shown


def test_a_turn_with_some_settings_is_answered_and_warns(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    as_persona: Callable[[str], duckdb.DuckDBPyConnection],
    audit: Audit,
) -> None:
    monkeypatch.setenv(tracing.PUBLIC_KEY, "public")
    monkeypatch.setenv(tracing.SECRET_KEY, "secret")
    answer = ask("accountant-chicago", QUESTION, as_persona=as_persona, audit=audit)
    assert answer.citations
    assert "turn not traced" in capsys.readouterr().err


@pytest.mark.parametrize(
    "url",
    [
        "http://example.org",
        "http://user:pass@127.0.0.1:3000",  # pragma: allowlist secret
        "https://u:p@example.org",  # pragma: allowlist secret
    ],
)
def test_a_url_off_this_machine_over_http_or_with_credentials_is_refused(url: str) -> None:
    with pytest.raises(ValueError, match="holds no credentials"):
        tracing.provider(SETTINGS | {tracing.URL: url})


def test_an_eval_runs_golden_share_is_scored_on_its_own_trace(
    spans: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    posted: list[dict[str, Any]] = []

    def post(url: str, json: dict[str, Any], auth: tuple[str, str]) -> httpx.Response:
        posted.append({"url": url, "auth": auth, **json})
        return httpx.Response(200, request=httpx.Request("POST", url))

    monkeypatch.setattr(tracing.httpx, "post", post)
    trace = tracing.golden_score("run-1", 3, 4)
    (span,) = spans.get_finished_spans()
    assert span.context is not None
    assert trace == format(span.context.trace_id, "032x")
    assert dict(span.attributes or {}) == {"ledger_lab.eval_run": "run-1"}
    assert posted == [
        {
            "url": "http://127.0.0.1:1/api/public/scores",
            "auth": ("public", "secret"),
            "traceId": trace,
            "name": "golden",
            "value": 0.75,
            "dataType": "NUMERIC",
        }
    ]
