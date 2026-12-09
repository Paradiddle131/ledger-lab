"""The approval workflow: an agent proposes, a named person decides, and only an approval posts.

`Workflow.propose` starts a run that stops before posting; `Workflow.decide` resumes it with the
decision. A run is a LangGraph thread on a checkpointer, so its state outlives the process."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, NotRequired, Protocol, TypedDict

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

Status = Literal["waiting", "posted", "rejected"]


class Ledger(Protocol):
    def post(self, proposal: Mapping[str, Any]) -> str:
        """Posts the proposal in the ERP and returns its reference there."""
        ...


@dataclass(frozen=True)
class Decision:
    approver: str
    approved: bool


class Run(TypedDict):
    proposal: dict[str, Any]
    decision: NotRequired[dict[str, Any]]
    posted: NotRequired[str]


class Workflow:
    def __init__(self, ledger: Ledger, checkpointer: BaseCheckpointSaver) -> None:
        def wait(state: Run) -> dict[str, Any]:
            return {"decision": interrupt(state["proposal"])}

        def post(state: Run) -> dict[str, Any]:
            return {"posted": ledger.post(state["proposal"])}

        graph = StateGraph(Run)
        graph.add_node(wait)
        graph.add_node(post)
        graph.add_edge(START, "wait")
        graph.add_conditional_edges(
            "wait", lambda run: "post" if run["decision"]["approved"] else END, ["post", END]
        )
        graph.add_edge("post", END)
        self.graph = graph.compile(checkpointer=checkpointer)

    def propose(self, run_id: str, proposal: Mapping[str, Any]) -> Status:
        self.graph.invoke({"proposal": dict(proposal)}, self._config(run_id))
        return self.status(run_id)

    def decide(self, run_id: str, decision: Decision) -> Status:
        if self.status(run_id) != "waiting":
            raise ValueError(f"run {run_id} is not waiting for a decision")
        resume = {"approver": decision.approver, "approved": decision.approved}
        self.graph.invoke(Command(resume=resume), self._config(run_id))
        return self.status(run_id)

    def status(self, run_id: str) -> Status:
        values = self.graph.get_state(self._config(run_id)).values
        if "decision" not in values:
            return "waiting"
        return "posted" if "posted" in values else "rejected"

    @staticmethod
    def _config(run_id: str) -> Any:
        return {"configurable": {"thread_id": run_id}}
