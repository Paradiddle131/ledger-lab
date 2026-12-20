"""The eval suites as one Inspect AI task, run by `agent/evals/runs.py`; a resume reloads it."""

from inspect_ai import Task, task
from inspect_ai.dataset import Sample
from inspect_ai.scorer import Score, Target, accuracy, scorer
from inspect_ai.solver import Generate, TaskState, solver

from agent.evals import keep, runs

NO_VERDICT = frozenset({"infra", "INFRA", "CANNOT_RUN"})


@solver
def play_case():
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        item = runs.Item(state.epoch, state.metadata["suite"], state.metadata["case"])
        state.store.set(keep.VERDICT, runs.played(item))
        return state

    return solve


@scorer(metrics=[accuracy()])
def verdict():
    async def scored(state: TaskState, target: Target) -> Score:
        line = state.store.get(keep.VERDICT)
        if line["outcome"] in NO_VERDICT:
            return Score.unscored(metadata=line)
        return Score(value=1.0 if line["outcome"] in ("right", "PASS") else 0.0, metadata=line)

    return scored


@task
def evals(case: str | None = None, suite: str = runs.BOTH) -> Task:
    """Each case's input is its id, so questions stay out of Inspect's log."""
    samples = [
        Sample(
            id=f"{i.suite}/{i.case}",
            input=f"{i.suite}/{i.case}",
            metadata={"suite": i.suite, "case": i.case},
        )
        for i in runs.items(case, 1, suite)
    ]
    return Task(dataset=samples, solver=play_case(), scorer=verdict())
