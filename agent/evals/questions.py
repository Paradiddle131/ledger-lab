"""Real written questions to the UK Department for Transport, scored as answered or refused.

`--draw <term>...` prints a seeded draw of its answered Commons questions the API finds for any
term, to label in `questions.yaml`; `--share` prints each draw's share asking a payments-made
figure; without either, each is asked on the sample build and each outcome's share printed."""

import argparse
import json
import random
import sys
import tempfile
from collections.abc import Callable, Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx
import yaml

from agent.ask import NO_ROWS, TURN_CAPPED, Audit, ask, load_context
from agent.audit import FileLog
from agent.evals.report import wilson
from agent.evals.score import personas_over
from agent.hosted import ModelUnavailable
from agent.integrity import WITHHELD, declined
from agent.model import Model

API = "https://questions-statements-api.parliament.uk/api/writtenquestions/questions"
FILTER = {"answeringBodies": 27, "answered": "Answered", "house": "Commons"}
WINDOW = {"tabledWhenFrom": "2025-04-01", "tabledWhenTo": "2026-03-31"}
# The Department's accountant sees no group-total row on the sample build.
PERSONA = "group-controller"
QUESTIONS = Path(__file__).with_name("questions.yaml")
OUTCOMES = ("answered", "wrongly answered", "rightly refused", "wrongly refused")
Get = Callable[[str, Mapping[str, Any]], Any]


def fetch(url: str, params: Mapping[str, Any]) -> Any:
    reply = httpx.get(url, params=dict(params), timeout=60)
    reply.raise_for_status()
    return reply.json()


def draw(
    terms: Sequence[str],
    get: Get = fetch,
    size: int = 40,
    seed: int = 0,
    drawn: Collection[str] = (),
) -> list[dict[str, Any]]:
    """A seeded sample of questions the API finds for any term (it searches answers too), not
    `drawn` before, each with its full text: the listing cuts it short."""
    listed: dict[str, dict[str, Any]] = {}
    for term in terms:
        seen = 0
        while True:
            page = get(API, FILTER | WINDOW | {"searchTerm": term, "take": 100, "skip": seen})
            seen += len(page["results"])
            listed |= {row["value"]["uin"]: row["value"] for row in page["results"]}
            if not page["results"] or seen >= page["totalResults"]:
                break
    pool = [listed[uin] for uin in sorted(set(listed) - set(drawn))]
    picked = random.Random(seed).sample(pool, size)  # noqa: S311
    rows = []
    for value in sorted(picked, key=lambda v: v["uin"]):
        text = get(f"{API}/{value['id']}", {})["value"]["questionText"]
        rows.append({"uin": value["uin"], "tabled": value["dateTabled"][:10], "question": text})
    return rows


def read(path: Path = QUESTIONS) -> list[dict[str, Any]]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))["draws"]


def shares(draws: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for d in draws:
        asking = sum(q["asks_payments"] for q in d["questions"])
        low, high = wilson(asking, len(d["questions"]))
        row = {"terms": d["terms"], "asks_payments": asking, "of": len(d["questions"])}
        out.append(row | {"low": round(low, 4), "high": round(high, 4)})
    return out


def outcome(answerable: bool, answered: bool) -> str:
    if answered:
        return OUTCOMES[0] if answerable else OUTCOMES[1]
    return OUTCOMES[3] if answerable else OUTCOMES[2]


def asked(
    rows: Sequence[Mapping[str, Any]],
    as_persona: Any,
    audit: Callable[[], Audit],
    model: Model | None = None,
) -> list[dict[str, Any]]:
    """Answered: the reply cites a query and shows its figures. `ran`: a query ran at all."""
    out, queries = [], load_context()
    for row in rows:
        try:
            answer = ask(
                PERSONA, row["question"], as_persona=as_persona, audit=audit(), model=model
            )
        except ModelUnavailable as error:
            out.append({"uin": row["uin"], "outcome": "infra", "reason": str(error)})
            continue
        if answer.text == TURN_CAPPED:
            out.append({"uin": row["uin"], "outcome": "infra", "reason": "turn cap"})
            continue
        figureless = answer.text in {WITHHELD, NO_ROWS} or declined(answer.text, queries)
        answered = bool(answer.citations) and not figureless
        result = {"uin": row["uin"], "outcome": outcome(row["answerable"], answered)}
        out.append(result | {"ran": bool(answer.citations)})
    return out


def tally(results: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    judged = [r["outcome"] for r in results if r["outcome"] != "infra"]
    out = []
    for name in OUTCOMES:
        low, high = wilson(judged.count(name), len(judged))
        row = {"outcome": name, "count": judged.count(name), "of": len(judged)}
        out.append(row | {"low": round(low, 4), "high": round(high, 4)})
    return out + [{"ran": sum(bool(r.get("ran")) for r in results), "of": len(judged)}]


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--draw", nargs="+", metavar="TERM", help="print a new draw to label")
    parser.add_argument("--share", action="store_true", help="print each draw's payments share")
    parser.add_argument("--warehouse", type=Path, help="a local build over the committed samples")
    args = parser.parse_args(argv)
    if args.draw:
        drawn = {q["uin"] for d in read() for q in d["questions"] + d["left_out"]}
        rows = draw(args.draw, drawn=drawn)
        print(yaml.safe_dump(rows, sort_keys=False, allow_unicode=True, width=100))
        return 0
    if args.share:
        print(json.dumps(shares(read()), indent=2))
        return 0
    with tempfile.TemporaryDirectory(prefix="questions-") as scratch:
        from tests.models.dbt_build import build_data, built, git_out

        warehouse = args.warehouse or built(Path(scratch), "sample").database
        data = build_data(warehouse.parent)
        release = git_out("rev-parse", "HEAD")

        def audit() -> Audit:
            records = Path(tempfile.mkdtemp(dir=scratch))
            return Audit(FileLog(records / "log.jsonl", records / "kept"), release, data)

        with personas_over(warehouse) as as_persona:
            results = asked([q for d in read() for q in d["questions"]], as_persona, audit)
    print(json.dumps({"results": results, "outcomes": tally(results)}, indent=2))
    return 2 if any(r["outcome"] == "infra" for r in results) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
