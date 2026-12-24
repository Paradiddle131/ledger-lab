"""Reads how long the City's contracts may be extended from their published originals, and lands it
as `contract-options`: months, days, a page, the PDF's SHA-256 and flags, never contract text.

Run by hand: it spends model credits and needs `pdftotext`, `pdftoppm` and `tesseract`. A rerun
reads only what `KEPT` lacks. A link the landing blanked is never looked up elsewhere.
"""

import hashlib
import io
import json
import os
import re
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Lock
from typing import Any

import anthropic
import duckdb
import httpx

from agent.claude import client_from_config
from ingest import lineage
from ingest.bucket import Bucket
from ingest.fetch import MAX_IN_MEMORY, FetchError, land_files, landing, location
from ingest.fetch import download as fetched
from ingest.personal import PASSED_ON

NAME, SOURCE = "contract-options", "chicago-contracts"
MODEL = "claude-haiku-5-5"
# The only file that lands.
SHA256 = (
    "069e5fbd682e556d015beee63fdb3295bc1e3b980110c34e369d5ab97692dadf"  # pragma: allowlist secret
)
KEPT = Path("logs/contract-options.jsonl")
VIEWER = "https://ecm.chicago.gov/eSMARTContracts/service/DPSWebDocumentViewer"
# Few at once: the City asks for no disproportionate load.
AT_ONCE = 3
COLUMNS = (
    "contract_number varchar, option_months integer, bridge_days integer, page integer,"
    " until_new_award boolean, until_orders_finish boolean, contradicts_itself boolean,"
    " pdf_sha256 varchar"
)
FIELDS = tuple(column.split()[0] for column in COLUMNS.split(",")[1:-1])
# A latest end date at or after the data's cut-off, and moved: only those can be past an option.
# The link is null where the landing blanked it: any row of the contract names a hashed vendor.
IN_SCOPE = """
select purchase_order_contract_number as contract,
    case when not bool_or(vendor_name like 'person:%')
        then max(nullif(contract_pdf, '')) filter (revision_number = '0') end as link
from read_parquet(?)
group by contract
having count(distinct nullif(end_date, '')) > 1
    and max(end_date) >= (select max(approval_date) from read_parquet(?))
    and coalesce(max(end_date) filter (revision_number = '0'), '') <> ''
    and regexp_matches(any_value(contract_type), '^(PRO SERV|ARCH|COMMODITIES|WORK SERV)')
order by contract
"""

# What a page must say to be shown to the model, the most telling first.
TELLING = (
    r"extension option|term extension|option to (?:unilaterally )?(?:extend|renew)",
    r"\b181\b|until such time as a new contract|continuity of (?:service|supply)",
    r"extend (?:the term of )?(?:this|the) (?:contract|agreement|term)"
    r"|(?:renewal|option) (?:term|period)",
    r"in progress as of the end of the term"
    r"|additional [\w() -]{0,30}(?:month|year)s?[\w() -]{0,8} (?:term|period)",
)
CONTENTS = re.compile(r"\.{8}|(?:\. ){8}")
MOST_PAGES = 8

RULES = """You read pages of one original city contract and report how far they let its term be \
extended after the initial term. The text may come from a scan, with misread letters.
- wording: the words that grant the City's options to extend or renew, and those of the short \
extension below, copied as they stand, at most 120 words, without any person's name.
- options: EVERY way the text states how long those options run together, each as `times` \
extensions of `months`. They are alternatives or restatements of one another. Never leave one out \
or correct one from another, even when they disagree:
  "three additional 12-month terms or a single additional 36-month term": 3 x 12, 1 x 36.
  "sixty (36) months": 1 x 60, 1 x 36.
  "for up to twenty-four (24) months ... as a single thirty-six month extension or as up to three \
extensions, each no less than twelve months": 1 x 24, 1 x 24, 1 x 36, 3 x 12.
  Leave out the initial term itself. Empty if there is no such option.
- bridge_days: every length given, in days, for the one short extension that keeps services going \
while a new contract is procured, such as "up to 181 days". Empty if there is none. It is never \
one of the options.
- until_new_award: true if that short extension may instead run until a new contract is awarded.
- until_orders_finish: true if the contract may be extended so that task orders or work already \
started can be completed, or if the term itself is given as a length "or until completion of the \
project, whichever is later". A duty to finish work that leaves the term alone does not count.
- no_limit: true only if an option to extend is granted with no length anywhere. A sentence that \
merely reserves the right to use the options does not count.
- page: the number of the page that states the options, else the short extension; 0 if neither.
A table of contents states nothing. Special conditions replace general ones where both give the \
options."""


def _object(**properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": properties,
        "required": list(properties),
    }


NUMBER = {"type": "integer"}
FLAG = {"type": "boolean"}
ANSWER = _object(
    wording={"type": "string"},
    options={"type": "array", "items": _object(times=NUMBER, months=NUMBER)},
    bridge_days={"type": "array", "items": NUMBER},
    until_new_award=FLAG,
    until_orders_finish=FLAG,
    no_limit=FLAG,
    page=NUMBER,
)


class OptionsError(Exception):
    """A contract could not be read; the message holds none of its text."""


def in_scope(contracts: Path) -> list[tuple[str, str | None]]:
    with duckdb.connect() as db:
        return db.execute(IN_SCOPE, [str(contracts)] * 2).fetchall()


def download(link: str) -> bytes | None:
    """The original, never on disk as it may name people; None where no PDF is served."""
    params = {"id": link.rsplit("&id=", 1)[-1], "osName": "eContentContracts"}
    url = httpx.URL(VIEWER, params=params | {"el": "0", "image": "image"})
    out = io.BytesIO()
    fetched({"url": url}, out, MAX_IN_MEMORY)
    return out.getvalue() if out.getvalue().startswith(b"%PDF") else None


def _tool(given: bytes, *command: str) -> bytes:
    # Parallel `tesseract` runs that each take every core stall one another.
    env = {n: os.environ[n] for n in PASSED_ON if n in os.environ} | {"OMP_THREAD_LIMIT": "1"}
    done = subprocess.run(command, input=given, capture_output=True, env=env, timeout=600)  # noqa: S603
    if done.returncode:
        raise OptionsError(f"{command[0]} exit {done.returncode}")
    return done.stdout


def page_texts(pdf: bytes) -> list[str]:
    """Each page's text, read from its image where the page holds next to none."""
    text = _tool(pdf, "pdftotext", "-layout", "-", "-").decode(errors="replace")
    pages = text.split("\f")[:-1]
    for n, page in enumerate(pages, 1):
        if len(page.split()) < 25:
            image = _tool(pdf, "pdftoppm", "-r", "150", "-gray", "-f", str(n), "-l", str(n), "-")
            seen = _tool(image, "tesseract", "-", "-", "--psm", "6")
            pages[n - 1] = seen.decode(errors="replace")
    return pages


def telling_pages(pages: Sequence[str]) -> dict[int, str]:
    """By number, the pages that may state an extension."""
    ranked: list[tuple[int, int, int]] = []
    for n, text in enumerate(pages, 1):
        flat = re.sub(r"\s+", " ", text)
        hits = [i for i, words in enumerate(TELLING) if re.search(words, flat, re.I)]
        if hits and len(CONTENTS.findall(flat)) < 5:
            ranked.append((hits[0], -len(hits), n))
    kept = sorted(n for *_, n in sorted(ranked)[:MOST_PAGES])
    return {n: re.sub(r"[ \t]+", " ", pages[n - 1]) for n in kept}


def ask(client: Any, shown: Mapping[int, str]) -> dict[str, Any]:
    prompt = "\n\n".join(f"=== page {n} ===\n{text}" for n, text in shown.items())
    answered = client.messages.create(
        model=MODEL,
        max_tokens=16000,
        system=RULES,
        messages=[{"role": "user", "content": prompt}],
        thinking={"type": "adaptive"},
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": ANSWER}},
    )
    if answered.stop_reason != "end_turn":
        raise OptionsError(f"the model stopped on {answered.stop_reason}")
    return json.loads(next(b.text for b in answered.content if b.type == "text"))


def reading(said: Mapping[str, Any]) -> dict[str, Any]:
    """The shortest length stated, and whether the lengths disagree."""
    months = {way["times"] * way["months"] for way in said["options"]}
    days = set(said["bridge_days"])
    stated = bool(months or days) and not said["no_limit"]
    return {
        "option_months": min(months, default=0) if stated else None,
        "bridge_days": min(days, default=0) if stated else None,
        "page": said["page"] or None,
        "until_new_award": said["until_new_award"],
        "until_orders_finish": said["until_orders_finish"],
        "contradicts_itself": len(months) > 1 or len(days) > 1,
    }


def read(contract: str, link: str | None, client: Any) -> tuple[Any, ...]:
    if link is None or (pdf := download(link)) is None:
        return (contract, *[None] * 7)
    shown = telling_pages(page_texts(pdf))
    said: dict[str, Any] = reading(ask(client, shown)) if shown else {}
    sha = hashlib.sha256(pdf).hexdigest()
    return (contract, *(said.get(name) for name in FIELDS), sha)


def parquet(rows: Sequence[tuple[Any, ...]]) -> bytes:
    with tempfile.TemporaryDirectory() as folder, duckdb.connect() as db:
        db.execute(f"create table options ({COLUMNS})")
        db.executemany("insert into options values (?, ?, ?, ?, ?, ?, ?, ?)", rows)
        out = Path(folder) / NAME
        db.table("options").order("contract_number").write_parquet(str(out))
        return out.read_bytes()


def scope(place: Path | Bucket) -> list[tuple[str, str | None]]:
    if isinstance(place, Path):
        return in_scope(place / SOURCE)
    with tempfile.NamedTemporaryFile() as held:
        held.write(place.read(SOURCE))
        held.flush()
        return in_scope(Path(held.name))


def main() -> None:
    client, place = client_from_config(os.environ), landing()
    contracts, writing = scope(place), Lock()
    KEPT.parent.mkdir(exist_ok=True)
    lines = KEPT.read_text().splitlines() if KEPT.exists() else []
    kept = {row[0]: tuple(row) for row in map(json.loads, lines)}

    def one(contract: str, link: str | None) -> tuple[Any, ...] | str:
        if link is not None and contract in kept:
            return kept[contract]
        try:
            row = read(contract, link, client)
        except (OptionsError, FetchError, anthropic.APIError, subprocess.TimeoutExpired) as error:
            why = str(error) if isinstance(error, OptionsError) else type(error).__name__
            return f"contract {contract}: {why}"
        if row[-1] is not None:
            with writing, KEPT.open("a") as out:
                out.write(json.dumps(row) + "\n")
        return row

    with ThreadPoolExecutor(AT_ONCE) as pool:
        done = list(pool.map(lambda contract: one(*contract), contracts))
    if failed := [row for row in done if isinstance(row, str)]:
        raise SystemExit("options: nothing landed, run again; " + "; ".join(failed))
    rows = [row for row in done if not isinstance(row, str)]
    data, linked = parquet(rows), sum(link is not None for _, link in contracts)
    sha, read_ = hashlib.sha256(data).hexdigest(), sum(row[-1] is not None for row in rows)
    print(f"options: {read_} of {linked} originals read, {len(rows)} contracts in scope, {sha}")
    if sha != SHA256:
        raise SystemExit("options: nothing landed; review `KEPT`, then record this SHA-256")
    [landed] = land_files(NAME, place, {NAME: data})
    lineage.posted(NAME, (SOURCE,), location(place), sha)
    print(f"options: landed at {landed}")


if __name__ == "__main__":
    main()
