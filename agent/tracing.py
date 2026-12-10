"""Traces each agent turn and each eval run's golden score in the stack's Langfuse.

Off unless `LEDGER_LAB_TRACING_URL`, `LEDGER_LAB_TRACING_PUBLIC_KEY` and
`LEDGER_LAB_TRACING_SECRET_KEY` are set: `make stack-up PROFILE=tracing` writes the keys, and the
URL is `http://$(docker compose port tracing 3000)`. A span holds only fields the audit record
keeps in clear, never the question, the answer, a query's values or its rows."""

import base64
import os
import sys
from collections.abc import Mapping
from typing import Any

import httpx
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import Tracer

URL = "LEDGER_LAB_TRACING_URL"
PUBLIC_KEY = "LEDGER_LAB_TRACING_PUBLIC_KEY"
SECRET_KEY = "LEDGER_LAB_TRACING_SECRET_KEY"  # noqa: S105  # pragma: allowlist secret
GOLDEN = "golden"
# The keys go in clear over http, so only to the stack on this machine.
LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})

_providers: dict[tuple[str, str, str], TracerProvider] = {}


def _settings(environ: Mapping[str, str]) -> tuple[str, str, str] | None:
    values = tuple(environ.get(name, "").strip() for name in (URL, PUBLIC_KEY, SECRET_KEY))
    if not any(values):
        return None
    if not all(values):
        raise ValueError(f"tracing needs all of {URL}, {PUBLIC_KEY} and {SECRET_KEY}, or none")
    url, public, secret = values
    parts = httpx.URL(url)
    if parts.userinfo or (parts.scheme != "https" and parts.host not in LOOPBACK):
        raise ValueError(f"{URL} is https, or http on this machine, and holds no credentials")
    return url.rstrip("/"), public, secret


def provider(environ: Mapping[str, str] = os.environ) -> TracerProvider | None:
    """The provider exporting to the configured Langfuse, made once per setting; None when off."""
    settings = _settings(environ)
    if settings is None:
        return None
    if settings not in _providers:
        url, public, secret = settings
        made = TracerProvider(resource=Resource.create({"service.name": "ledger-lab-agent"}))
        exporter = OTLPSpanExporter(
            endpoint=f"{url}/api/public/otel/v1/traces",
            headers={
                "Authorization": "Basic " + _basic(public, secret),
                # Without it Langfuse 4 shows spans only after a delay of up to 15 minutes.
                "x-langfuse-ingestion-version": "4",
            },
        )
        made.add_span_processor(BatchSpanProcessor(exporter))
        _providers[settings] = made
    return _providers[settings]


def _basic(public: str, secret: str) -> str:
    return base64.b64encode(f"{public}:{secret}".encode()).decode()


def _tracer(environ: Mapping[str, str]) -> Tracer | None:
    made = provider(environ)
    return None if made is None else made.get_tracer("ledger-lab")


def turn(record: Mapping[str, Any], environ: Mapping[str, str] = os.environ) -> None:
    """One span for an agent turn, from its written audit record. Never raises: the turn is
    already recorded, so a tracing fault is printed and the answer still given."""
    try:
        _turn(record, environ)
    except Exception as error:
        print(f"tracing: turn not traced: {type(error).__name__}: {error}", file=sys.stderr)


def _turn(record: Mapping[str, Any], environ: Mapping[str, str]) -> None:
    tracer = _tracer(environ)
    if tracer is None:
        return
    asker = record["asker"]
    attributes: dict[str, Any] = {
        "langfuse.session.id": asker["session"],
        "ledger_lab.turn": asker["turn"],
        "ledger_lab.persona": asker.get("persona", ""),
        "ledger_lab.agent": record["agent"],
        "ledger_lab.outcome": record["outcome"],
        "ledger_lab.reason": record.get("reason", ""),
        "ledger_lab.release": record["release"]["commit"],
        "ledger_lab.metrics": [f"{m['name']}@{m['version']}" for m in record["metrics"]],
        "ledger_lab.runs": len(record["runs"]),
        "ledger_lab.audit.seq": record["seq"],
        "ledger_lab.audit.digest": record["digest"],
    }
    with tracer.start_as_current_span("agent turn", attributes=attributes):
        pass


def golden_score(
    run: str, right: int, total: int, environ: Mapping[str, str] = os.environ
) -> str | None:
    """A span for eval run `run` carrying its golden-set share right as a score; returns the
    trace id, or None when tracing is off. Raises `ValueError` on bad settings and
    `httpx.HTTPError` on a refused score."""
    tracer = _tracer(environ)
    settings = _settings(environ)
    if tracer is None or settings is None:
        return None
    with tracer.start_as_current_span("eval run", attributes={"ledger_lab.eval_run": run}) as span:
        trace = format(span.get_span_context().trace_id, "032x")
    url, public, secret = settings
    score = {"traceId": trace, "name": GOLDEN, "value": right / total, "dataType": "NUMERIC"}
    httpx.post(f"{url}/api/public/scores", json=score, auth=(public, secret)).raise_for_status()
    return trace


def flush(environ: Mapping[str, str] = os.environ) -> None:
    """Sends every finished span now; a run ending in `sys.exit` flushes on its own."""
    made = provider(environ)
    if made is not None and not made.force_flush():
        print("tracing: spans not sent before the timeout", file=sys.stderr)
