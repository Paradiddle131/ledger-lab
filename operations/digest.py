"""The weekly stack digest: what changed upstream that Dependabot cannot see.

    python3 -I operations/digest.py [--days 7] > digest.md

Reads Google Cloud release notes, OpenRouter's catalogue and the endpoints of the models the lab
calls, and Anthropic's deprecations; stdlib only, no key. A failing source prints one line.
"""

import argparse
import datetime as dt
import json
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable
from html import unescape

GCP = {"BigQuery": "bigquery", "Dataplex": "dataplex"}
OPENROUTER = ["nvidia/nemotron-3-ultra-550b-a55b:free", "liquid/d1.3"]  # nightly free run, judge
CLAUDE = ["claude-haiku-5-5"]
ATOM = "{http://www.w3.org/2005/Atom}"


def get(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "stack-digest"})  # noqa: S310
    with urllib.request.urlopen(request, timeout=30) as answer:  # noqa: S310 (fixed https URLs)
        return answer.read()


def unreachable(error: Exception) -> str:
    return f"unreachable: {type(error).__name__}: {error}"


def text(html: str) -> str:
    return unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))).strip()


def gcp(since: dt.datetime) -> list[str]:
    lines = []
    for label, slug in GCP.items():
        try:
            page = get(f"https://docs.cloud.google.com/feeds/{slug}-release-notes.xml")
            feed = ET.fromstring(page)  # noqa: S314 (Google's own feed)
            entries = [
                (e, dt.datetime.fromisoformat(e.findtext(f"{ATOM}updated", "")))
                for e in feed.iter(f"{ATOM}entry")
            ]
        except Exception as error:
            lines.append(f"{label}: {unreachable(error)}")
            continue
        for entry, day in entries:
            if day < since:
                continue
            html = entry.findtext(f"{ATOM}content") or ""
            for head, body in re.findall(r"<h3>(.*?)</h3>(.*?)(?=<h3>|\Z)", html, re.S):
                lines.append(f"{label} {day:%m-%d} {text(head)}: {text(body)[:160]}")
    return lines


def openrouter(since: dt.datetime) -> list[str]:
    try:
        models = json.loads(get("https://openrouter.ai/api/v1/models"))["data"]
        free = [m for m in models if m["id"].endswith(":free")]
        lines = [f"{len(models)} models, {len(free)} free"]
        for m in free:
            if dt.datetime.fromtimestamp(m.get("created", 0), dt.UTC) >= since:
                lines.append(f"new free model: {m['id']}")
    except Exception as error:
        lines = [f"catalogue: {unreachable(error)}"]
    for model in OPENROUTER:
        try:
            data = json.loads(get(f"https://openrouter.ai/api/v1/models/{model}/endpoints"))["data"]
            ends = f", expires {data['expiration_date']}" if data.get("expiration_date") else ""
            lines += [
                f"{model} on {end['provider_name']}: status {end.get('status')}, "
                f"uptime {end.get('uptime_last_30m')}%, prompt {end['pricing'].get('prompt')}{ends}"
                for end in data["endpoints"]
            ]
        except Exception as error:
            lines.append(f"{model}: {unreachable(error)}")
    return lines


def anthropic() -> list[str]:
    page = get("https://platform.claude.com/docs/en/about-claude/model-deprecations.md").decode()
    rows = [
        r.strip() for r in page.splitlines() if r.startswith("|") and any(m in r for m in CLAUDE)
    ]
    return rows or [f"no deprecation row for {', '.join(CLAUDE)}"]


def digest(since: dt.datetime) -> str:
    sources: dict[str, Callable[[], list[str]]] = {
        "Google Cloud release notes": lambda: gcp(since),
        "OpenRouter": lambda: openrouter(since),
        "Anthropic deprecations": anthropic,
    }
    out = [f"# Stack digest since {since:%Y-%m-%d}"]
    for title, read in sources.items():
        try:
            lines = read() or ["nothing new"]
        except Exception as error:  # one feed down must not hide the others
            lines = [unreachable(error)]
        out += ["", f"## {title}", *(f"- {line}" for line in lines)]
    return "\n".join(out).replace("@", "@\u200b") + "\n"  # a feed's @name must not notify anyone


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--days", type=int, default=7)
    days = parser.parse_args().days
    sys.stdout.write(digest(dt.datetime.now(dt.UTC) - dt.timedelta(days=days)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
