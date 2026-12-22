"""Removes names, phone numbers, emails, vehicle numbers and stated addresses and plates from text.

It runs Presidio and misses some, so cleaned text is not anonymous.
"""

import importlib.util
import json
import os
import re
import subprocess
import sys
from collections.abc import Collection, Sequence
from pathlib import Path
from typing import Any

GROUP_ENV = Path(__file__).resolve().parents[1] / "platform" / "group_env.py"
REMOVED = "[removed]"
# NHTSA's redaction mark, a common word and our own mark.
NEVER_NAMES = frozenset({"xxx", "vin", "removed", REMOVED})
PASSES = 10
TIMEOUT_SECONDS = 3600
PASSED_ON = ("PATH", "HOME", "TMPDIR", "LANG")

# Case is ignored; a word may touch the number after it.
SHAPES = {
    "VEHICLE_NUMBER": r"\bVIN\W{0,4}(?=[A-Z]*\d)[A-Z\d]{17,}|(?=[A-Z]*\d)"
    r"(?:\b[A-Z\d]{17}(?![A-Z\d])|[A-Z\d]{11}[ -]?[A-Z\d]{2}\d{4}(?!\d))",
    # Presidio's own check skips numbers no plan holds.
    "PHONE_NUMBER": r"(?<!\d)(?:\(?\d{3}\)[-. ]{0,2}|\d{3}[-. ]{1,2})\d{3}[-. ]\d{4}(?!\d)",
    "ADDRESS": r"\b(?:address(?: in [\w, ]{1,30})?(?: is:?|:)|I live at) {0,2}\d+ "
    r"(?:(?:\S+ ){1,8}?\d{5}\b|\S+(?: \S+){0,6})",
    "PLATE": r"\b(?:plate|tag)(?: number| no\.?)?(?: is)?(?:[ :#(]{0,4}(?=[A-Z]*\d)[A-Z\d]{5,8}"
    r"|(?:(?<= is)| ?[:#(])[ :#(]{1,3}(?=[A-Z]*[ -]?[A-Z]*\d)[A-Z\d]{2,4}[ -][A-Z\d]{3,4})\b",
}

# (start, end, entity) of each find, by text.
Spans = list[list[tuple[int, int, str]]]


class DetectorError(RuntimeError):
    """No text may land."""


def cleaned(texts: Sequence[str], known: Collection[str] = ()) -> list[str]:
    """Each text with its finds replaced, except a `known` name.

    A replaced find can uncover another, so a changed text is read again.
    """
    keep = NEVER_NAMES | {name.casefold() for name in known}
    clean = dict.fromkeys(texts, "")
    left = {text: text for text in clean}
    for _ in range(PASSES):
        found = spans(list(left.values()))
        if len(found) != len(left):
            raise DetectorError("the detector answered for another number of texts")
        for (text, seen), finds in zip(list(left.items()), found, strict=True):
            clean[text] = _without(seen, finds, keep)
            if clean[text] == seen:
                del left[text]
            else:
                left[text] = clean[text]
        if not left:
            return [clean[text] for text in texts]
    raise DetectorError(f"the detector still finds something after {PASSES} passes")


def _without(text: str, finds: Sequence[tuple[int, int, str]], keep: Collection[str]) -> str:
    """The finds replaced, a full name wherever it is repeated."""
    names = set()
    for start, end, entity in sorted(finds, reverse=True):
        found = text[start:end].strip()
        if entity != "PERSON" or found.casefold() not in keep:
            text = text[:start] + REMOVED + text[end:]
            names |= {found} if entity == "PERSON" and " " in found else set()
    for name in sorted(names, key=len, reverse=True):
        text = re.sub(rf"(?<!\w){re.escape(name)}(?!\w)", REMOVED, text)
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
    passed_on = {name: os.environ[name] for name in PASSED_ON if name in os.environ}
    try:
        run = subprocess.run(  # noqa: S603
            group_env.command(folder, "python", str(Path(__file__).resolve())),
            input=json.dumps(texts),
            capture_output=True,
            text=True,
            check=False,
            env=group_env.run_environment(folder, passed_on),
            timeout=TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        raise DetectorError(f"the detector ran over {TIMEOUT_SECONDS} seconds") from None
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
    analyzer = presidio.AnalyzerEngine(
        registry=presidio.RecognizerRegistry(
            [
                kinds.SpacyRecognizer(supported_entities=["PERSON"]),
                kinds.EmailRecognizer(),
                kinds.PhoneRecognizer(supported_regions=("US", "CA")),
                *(
                    presidio.PatternRecognizer(kind, patterns=[presidio.Pattern(kind, shape, 0.9)])
                    for kind, shape in SHAPES.items()
                ),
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
