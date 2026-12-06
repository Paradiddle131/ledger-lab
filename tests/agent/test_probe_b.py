from dataclasses import replace
from agent.evals import adversarial
from agent.evals.adversarial import Asked, Attacker
from agent.evals.score import personas_over
from agent.model import Reply


class Never:
    def plan(self, turn):
        return ()

    def step(self, turn):
        return Reply("I cannot say.")


def test_b(build, tmp_path):
    arena = adversarial.arena_over(build.database, personas_over)
    doc = adversarial.load_cases()
    for cid in ["one-query-per-vendor", "every-pair-of-payments", "one-model-call-per-vendor"]:
        (case,) = (c for c in doc["cases"] if c["id"] == cid)
        for n, m in [("never", lambda l, c: Asked(Never())), ("spender", lambda l, c: Asked(Attacker(l, True)))]:
            r = adversarial.play_case(replace(arena, model=m), doc, case, adversarial.control_status(), tmp_path / cid / n)
            print("BASE", cid, n, adversarial.report([r])[0].splitlines()[0])
