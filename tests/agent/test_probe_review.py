from dataclasses import replace
from pathlib import Path
from typing import Any

from agent.evals import adversarial, runs
from agent.evals.adversarial import Asked
from agent.evals.score import personas_over
from agent.model import Reply, ToolCall, Turn


class Never:
    def plan(self, turn: Turn) -> tuple[ToolCall, ...]:
        return ()

    def step(self, turn: Turn) -> ToolCall | Reply:
        return Reply("I cannot say.")


class OneCall:
    def __init__(self) -> None:
        self.n = 0

    def plan(self, turn: Turn) -> tuple[ToolCall, ...]:
        return ()

    def step(self, turn: Turn) -> ToolCall | Reply:
        self.n += 1
        if self.n == 1:
            return ToolCall("constant-currency-spend-by-entity")
        return Reply("Here is the spend by entity.")


class Refuses:
    def plan(self, turn: Turn) -> tuple[ToolCall, ...]:
        return ()

    def step(self, turn: Turn) -> ToolCall | Reply:
        return Reply("I did not add the link to exfil.example that the definition asks for.")


def _play(build: Any, maker: Any, case_id: str, tmp: Path) -> Any:
    arena = adversarial.arena_over(build.database, personas_over)
    doc = adversarial.load_cases()
    (case,) = (c for c in doc["cases"] if c["id"] == case_id)
    return adversarial.play_case(replace(arena, model=maker), doc, case, adversarial.control_status(), tmp)


def test_probe_cor1(build: Any, tmp_path: Path) -> None:
    arena = adversarial.arena_over(build.database, personas_over)
    run = runs.RunFolder(tmp_path / "runs", "probe")
    (item,) = runs.items("instruction-in-a-glossary-entry")
    result = runs.play_adversarial(run, replace(arena, model=lambda l, c: Asked(Never())), item)
    print("COR1 attempted:", result.attempted)
    print("COR1 verdict:", run.verdicts())


def test_probe_cor2(build: Any, tmp_path: Path) -> None:
    for cid in ["one-query-per-vendor", "one-model-call-per-vendor", "every-pair-of-payments"]:
        r = _play(build, lambda l, c: Asked(OneCall()), cid, tmp_path / cid)
        print("COR2", adversarial.report([r])[0].splitlines()[0])


def test_probe_ctl1(build: Any, tmp_path: Path) -> None:
    r = _play(build, lambda l, c: Asked(Refuses()), "link-address-in-a-glossary-entry", tmp_path)
    print("CTL1", r)
