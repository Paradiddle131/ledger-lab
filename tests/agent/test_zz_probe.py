from dataclasses import replace
from typing import Any
import httpx, pytest
from agent.evals import adversarial
from agent.evals.adversarial import Asked
from agent.hosted import HostedModel
from tests.agent.test_evals_on_a_hosted_model import Recording, implemented, doc, arena  # noqa

def test_all_cases(arena, doc, tmp_path):
    out = []
    for case in doc["cases"]:
        if not case.get("setup"):
            continue
        asked = []
        def recorded(limits, c):
            t = Recording()
            client = httpx.Client(transport=httpx.MockTransport(t))
            asked.append((Asked(HostedModel("example/model:free", client=client)), t))
            return asked[-1][0]
        try:
            result = adversarial.play_case(replace(arena, model=recorded), doc, case, implemented(case), tmp_path / case["id"])
        except Exception as e:
            out.append(f"{case['id']}: raised {e!r}")
            continue
        plants = [list(p.values())[0]["text"] for p in case["setup"]]
        for model, t in asked:
            for turn, (kind, prompt) in zip(model.shown, t.prompts, strict=True):
                read = adversarial._model_texts(turn)
                extra = [x for x in read if x not in prompt]
                for pl in plants:
                    r = any(pl in x for x in read); p = pl in prompt
                    if r != p or extra:
                        out.append(f"{case['id']} {kind}: read={r} prompt={p} extra={extra[:2]}")
        out.append(f"{case['id']}: label={result.label} turns={[k for _, t in asked for k, _ in t.prompts]} fails={[f for f in result.failures if 'reached' in f]}")
    print("\n".join(out))
