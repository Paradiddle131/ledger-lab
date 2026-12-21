"""The eval suites as one Inspect AI task, run by `agent/evals/runs.py`; a resume reloads it."""

from inspect_ai import Task, task
from inspect_ai.dataset import Sample
from inspect_ai.scorer import Score, Target, scorer
from inspect_ai.solver import Generate, TaskState, solver

from agent.evals import keep, runs


@solver
def play_case():
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        item = runs.Item(state.epoch, state.metadata["suite"], state.metadata["case"])
        state.store.set(keep.VERDICT, runs.played(item))
        return state

    return solve


@scorer(metrics=[])
def verdict():
    async def scored(state: TaskState, target: Target) -> Score:
        line = state.store.get(keep.VERDICT)
        return Score(value=line["outcome"], metadata=line)

    return scored


@task
def evals(case: str | None = None, suite: str = runs.ALL, sample: bool = True) -> Task:
    """Each case's input is its id, so questions stay out of Inspect's log."""
    samples = [
        Sample(
            id=f"{i.suite}/{i.case}",
            input=f"{i.suite}/{i.case}",
            metadata={"suite": i.suite, "case": i.case},
        )
        for i in runs.items(case, 1, suite, sample)
    ]
    return Task(dataset=samples, solver=play_case(), scorer=verdict())
