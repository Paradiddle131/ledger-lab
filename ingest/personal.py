"""Removes people's names, phone numbers, emails and vehicle numbers from free text.

It runs Presidio in the `privacy` group's environment and misses some names, so cleaned text is
not anonymous.
"""

import importlib.util
import json
import os
import subprocess
import sys
from collections.abc import Collection, Sequence
from pathlib import Path
from typing import Any

GROUP_ENV = Path(__file__).resolve().parents[1] / "platform" / "group_env.py"
REMOVED = "[removed]"
# NHTSA's redaction mark, and a common word.
NEVER_NAMES = frozenset({"xxx", "vin"})

# (start, end, entity) of each find, by text.
Spans = list[list[tuple[int, int, str]]]


class DetectorError(RuntimeError):
    """No text may land."""


def cleaned(texts: Sequence[str], known: Collection[str] = ()) -> list[str]:
    """Each text with its finds replaced, except a name that is one of the `known`."""
    keep = NEVER_NAMES | {name.casefold() for name in known}
    found = spans(texts)
    if len(found) != len(texts):
        raise DetectorError("the detector answered for another number of texts")
    return [_without(text, finds, keep) for text, finds in zip(texts, found, strict=True)]


def _without(text: str, finds: Sequence[tuple[int, int, str]], keep: Collection[str]) -> str:
    for start, end, entity in sorted(finds, reverse=True):
        if entity != "PERSON" or text[start:end].strip().casefold() not in keep:
            text = text[:start] + REMOVED + text[end:]
    return text


def spans(texts: Sequence[str]) -> Spans:
    spec = importlib.util.spec_from_file_location("group_env", GROUP_ENV)
    if spec is None or spec.loader is None:
        raise DetectorError(f"cannot load {GROUP_ENV.name}")
    group_env = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(group_env)
    try:
        folder = group_env.environment("privacy", offline=False)
    except group_env.UnbuiltError as error:
        raise DetectorError(str(error)) from None
    run = subprocess.run(  # noqa: S603
        group_env.command(folder, "python", str(Path(__file__).resolve())),
        input=json.dumps(texts),
        capture_output=True,
        text=True,
        check=False,
        env=group_env.run_environment(folder, dict(os.environ)),
    )
    if run.returncode != 0:
        # Its stderr can quote a text.
        raise DetectorError(f"the detector failed (exit status {run.returncode})")
    return [[(s, e, k) for s, e, k in finds] for finds in json.loads(run.stdout)]


def detect(texts: Sequence[str]) -> Spans:
    presidio: Any = importlib.import_module("presidio_analyzer")
    kinds: Any = importlib.import_module("presidio_analyzer.predefined_recognizers")
    engines: Any = importlib.import_module("presidio_analyzer.nlp_engine")
    engine = engines.SpacyNlpEngine([{"lang_code": "en", "model_name": "en_core_web_lg"}])
    engine.load()
    for pipe in ("tagger", "parser", "attribute_ruler", "lemmatizer"):
        engine.nlp["en"].disable_pipe(pipe)
    vehicle = presidio.Pattern("vin", r"\b(?=[A-Z0-9]*[0-9])[A-HJ-NPR-Z0-9]{17}\b", 0.9)
    # Presidio's own check skips numbers no plan holds.
    phone = presidio.Pattern("phone", r"\(?\b\d{3}\)?[-. ]{1,2}\d{3}[-. ]\d{4}\b", 0.9)
    analyzer = presidio.AnalyzerEngine(
        registry=presidio.RecognizerRegistry(
            [
                kinds.SpacyRecognizer(supported_entities=["PERSON"]),
                kinds.EmailRecognizer(),
                kinds.PhoneRecognizer(supported_regions=("US", "CA")),
                presidio.PatternRecognizer("VEHICLE_NUMBER", patterns=[vehicle]),
                presidio.PatternRecognizer("PHONE_NUMBER", patterns=[phone]),
            ],
            supported_languages=["en"],
        ),
        nlp_engine=engine,
        supported_languages=["en"],
    )
    found = presidio.BatchAnalyzerEngine(analyzer).analyze_iterator(
        texts, "en", batch_size=64, n_process=os.cpu_count() or 1
    )
    return [_apart([(r.start, r.end, r.entity_type) for r in finds]) for finds in found]


def _apart(finds: list[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
    """Overlapping finds joined."""
    joined: list[tuple[int, int, str]] = []
    for start, end, entity in sorted(finds):
        if joined and start < joined[-1][1]:
            first, last, kind = joined[-1]
            joined[-1] = (first, max(last, end), kind if kind == entity else "SEVERAL")
        else:
            joined.append((start, end, entity))
    return joined


if __name__ == "__main__":
    json.dump(detect(json.load(sys.stdin)), sys.stdout)
