"""The weekly stack digest (`operations/digest.py`) read from canned feeds, with no network."""

import datetime as dt
import json
import urllib.error

import pytest

from operations import digest

SINCE = dt.datetime(2026, 12, 13, tzinfo=dt.UTC)
FEED = (
    '<feed xmlns="http://www.w3.org/2005/Atom">'
    "<entry><updated>2026-12-18T00:00:00-08:00</updated><content>"
    "&lt;h3&gt;Feature&lt;/h3&gt;&lt;p&gt;A &amp;amp; B are GA.&lt;/p&gt;</content></entry>"
    "<entry><updated>2026-12-01T00:00:00-08:00</updated><content>&lt;h3&gt;Old&lt;/h3&gt;"
    "</content></entry></feed>"
)
MODELS = {
    "data": [
        {"id": "a/new:free", "created": SINCE.timestamp() + 60},
        {"id": "a/old:free", "created": SINCE.timestamp() - 60},
        {"id": "a/paid", "created": SINCE.timestamp() + 60},
    ]
}
ENDPOINTS = {
    "data": {
        "expiration_date": "2027-01-31",
        "endpoints": [
            {"provider_name": "P", "status": -5, "uptime_last_30m": 0, "pricing": {"prompt": "0"}}
        ],
    }
}
DEPRECATIONS = "| Model | State |\n| claude-haiku-5-5 | Active |\n| claude-old | Retired |\n"


def canned(missing: str = "") -> dict[str, bytes]:
    pages = {
        "/bigquery-release-notes.xml": FEED,
        "/dataplex-release-notes.xml": FEED,
        "/api/v1/models": json.dumps(MODELS),
        f"/{digest.OPENROUTER[1]}/endpoints": json.dumps(ENDPOINTS),
        "/model-deprecations.md": DEPRECATIONS,
    }
    return {k: v.encode() for k, v in pages.items() if k != missing}


@pytest.fixture
def web(monkeypatch: pytest.MonkeyPatch):
    def serve(missing: str = "") -> None:
        pages = canned(missing)

        def get(url: str) -> bytes:
            for end, page in pages.items():
                if url.endswith(end):
                    return page
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)  # type: ignore[arg-type]

        monkeypatch.setattr(digest, "get", get)

    return serve


def test_the_digest_keeps_what_changed_in_the_window_and_the_watched_models_state(web) -> None:
    web()
    lines = digest.digest(SINCE).splitlines()
    assert "- BigQuery 12-18 Feature: A & B are GA." in lines
    assert not any("Old" in line for line in lines)
    assert "- 3 models, 2 free" in lines
    assert "- new free model: a/new:free" in lines
    assert not any("a/old:free" in line or "a/paid" in line for line in lines)
    watched = f"- {digest.OPENROUTER[1]} on P: status -5, uptime% 0, prompt 0, expires 2027-01-31"
    assert watched in lines
    assert any(
        line.startswith(f"- {digest.OPENROUTER[0]}: unreachable: HTTPError") for line in lines
    )
    assert "- | claude-haiku-5-5 | Active |" in lines
    assert not any("claude-old" in line for line in lines)


@pytest.mark.parametrize(
    ("missing", "line", "kept"),
    [
        ("/api/v1/models", "- catalogue: unreachable: HTTPError", f"- {digest.OPENROUTER[1]} on P"),
        ("/dataplex-release-notes.xml", "- Dataplex: unreachable: HTTPError", "- BigQuery 12-18"),
        ("/model-deprecations.md", "## Anthropic deprecations\n- unreachable:", "- BigQuery 12-18"),
    ],
)
def test_a_feed_that_fails_is_one_line_and_the_others_still_print(
    web, missing: str, line: str, kept: str
) -> None:
    web(missing=missing)
    text = digest.digest(SINCE)
    assert line in text
    assert kept in text


def test_a_feed_with_a_bad_date_or_a_page_with_no_table_is_one_line(
    web, monkeypatch: pytest.MonkeyPatch
) -> None:
    web()
    served = digest.get
    naive = FEED.replace("2026-12-18T00:00:00-08:00", "2026-12-18T00:00:00").encode()
    pages = {"dataplex": naive, "deprecations": b"moved"}
    monkeypatch.setattr(
        digest,
        "get",
        lambda url: next((v for k, v in pages.items() if k in url), None) or served(url),
    )
    text = digest.digest(SINCE)
    assert "- Dataplex: unreachable: TypeError" in text
    assert "- BigQuery 12-18 Feature: A & B are GA." in text
    assert "## Anthropic deprecations\n- unreachable: ValueError" in text


def test_a_malformed_model_answer_is_one_line_and_a_feed_cannot_mention_anyone(
    web, monkeypatch: pytest.MonkeyPatch
) -> None:
    web()
    monkeypatch.setattr(digest, "OPENROUTER", [digest.OPENROUTER[1], "a/broken"])
    served = digest.get
    broken = json.dumps({"data": {"endpoints": [{"provider_name": "@someone"}]}}).encode()
    monkeypatch.setattr(digest, "get", lambda url: broken if "a/broken" in url else served(url))
    text = digest.digest(SINCE)
    assert "- a/broken: unreachable: KeyError: 'pricing'" in text
    assert f"- {digest.OPENROUTER[0]} on P: status -5" in text
    assert "@someone" not in text
