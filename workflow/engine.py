"""The approval workflow: an agent proposes, a named person decides, and only an approval posts.

`propose` drafts and waits; `decide` verifies and records the decision, then posts only if the
ledger rebuilds the signed proposal from today's books and draft. A run is a LangGraph thread
kept in PostgreSQL by `runs`, named by its inputs' HMAC: no guess is confirmable."""

import hmac
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import asdict
from datetime import datetime
from operator import itemgetter
from typing import Any, Literal, NotRequired, Protocol, TypedDict, cast

import psycopg
import rfc8785
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from psycopg.rows import DictRow, dict_row

from workflow.approval import Decision, Refused, seen, verify
from workflow.evidence import Evidence
from workflow.outcome import Outcome

Status = Literal["waiting", "rejected", "posted", "undone", "stopped"]


class Undone(RuntimeError):
    """The ERP refused part of an entry; the rest is taken back."""


class Ledger(Protocol):
    def draft(self, run: str, proposal: Mapping[str, Any]) -> str:
        """Drafts the entry, one per `run`, and returns its reference."""
        ...

    def rebuild(self, asked: Mapping[str, Any], draft: str) -> dict[str, Any]:
        """The proposal as today's books and the ERP's draft make it; refused when they cannot."""
        ...

    def post(self, draft: str) -> None: ...


class Run(TypedDict):
    run: str
    proposal: dict[str, Any]
    draft: str
    evidence: dict[str, Any]
    decision: NotRequired[dict[str, Any]]
    posted: NotRequired[bool]
    undone: NotRequired[bool]
    why: NotRequired[str]


@contextmanager
def runs() -> Iterator[PostgresSaver]:
    """The runs kept in the PostgreSQL database libpq's environment variables name."""
    with psycopg.Connection[DictRow].connect(autocommit=True, row_factory=dict_row) as db:
        saver = PostgresSaver(db)
        saver.setup()
        yield saver


def purge(saver: BaseCheckpointSaver, before: datetime) -> int:
    """Delete the runs last changed before `before`, whatever their status."""
    last: dict[str, datetime] = {}
    for kept in saver.list(None):
        run = kept.config.get("configurable", {})["thread_id"]
        at = datetime.fromisoformat(kept.checkpoint["ts"])
        last[run] = max(at, last.get(run, at))
    old = [run for run, at in last.items() if at < before]
    for run in old:
        saver.delete_thread(run)
    return len(old)


class Workflow:
    def __init__(
        self,
        ledger: Ledger,
        checkpointer: BaseCheckpointSaver,
        approvers: Mapping[str, Ed25519PublicKey],
        evidence: Evidence,
        key: bytes,
    ) -> None:
        self.key = key
        self.ledger = ledger
        self.checkpointer = checkpointer
        self.approvers = approvers
        self.evidence = evidence

        def draft(state: Run) -> dict[str, Any]:
            draft = ledger.draft(state["run"], state["proposal"])
            return {"draft": draft, "evidence": evidence.proposed(state["proposal"])}

        def wait(state: Run) -> dict[str, Any]:
            return {"decision": interrupt(state["proposal"])}

        def post(state: Run) -> dict[str, Any]:
            entry = state["evidence"], state["proposal"], state["draft"]
            if (undone := evidence.undone(*entry)) is not None:
                return {"undone" if undone else "posted": True}
            decision = Decision(**state.get("decision", {}))
            verify(approvers, decision, state["proposal"], state["evidence"]["salt"])
            self._unchanged(state, decision.seen)
            try:
                ledger.post(state["draft"])
            except Undone as refused:
                evidence.posted(*entry, undone=True)
                return {"undone": True, "why": str(refused)}
            evidence.posted(*entry)
            return {"posted": True}

        graph = StateGraph(Run)
        graph.add_node(draft)
        graph.add_node(wait)
        graph.add_node(post)
        graph.add_edge(START, "draft")
        graph.add_edge("draft", "wait")
        graph.add_conditional_edges(
            "wait", lambda run: "post" if run["decision"]["approved"] else END, ["post", END]
        )
        graph.add_edge("post", END)
        self.graph = graph.compile(checkpointer=checkpointer)

    @classmethod
    @contextmanager
    def connect(
        cls,
        ledger: Ledger,
        approvers: Mapping[str, Ed25519PublicKey],
        evidence: Evidence,
        key: bytes,
    ) -> Iterator["Workflow"]:
        with runs() as saver:
            yield cls(ledger, saver, approvers, evidence, key)

    def propose(self, proposal: Mapping[str, Any]) -> str:
        """Starts the run for these inputs, or continues theirs if it stopped before its approval.

        A run that stopped after its approval waits: its post may have landed."""
        run = self._name(proposal)
        session = proposal["requester"]["session"]
        config = self._config(run) | {"metadata": {"session": session}}
        with self.evidence.log.turn(f"run {run}"):
            snapshot = self.graph.get_state(self._config(run))
            for last in self.proposed_in(session)[-1:]:  # one conversation, one log
                self._holds(last)
            if not snapshot.values:
                self.graph.invoke(cast(Run, {"run": run, "proposal": dict(proposal)}), config)
            elif not snapshot.interrupts and "decision" not in snapshot.values:
                self.graph.invoke(None, config)
        return run

    def decide(self, run: str, decision: Decision) -> Status:
        """A second finds the run decided. An approval of what no longer holds is
        refused, and the run waits on."""
        with self.evidence.log.turn(f"run {run}"):
            if self.status(run) != "waiting":
                raise ValueError(f"run {run} is not waiting for a decision")
            state = self._kept(run)
            verify(self.approvers, decision, state["proposal"], state["evidence"]["salt"])
            if decision.approved:
                self._unchanged(state, decision.seen)
            self._decided(run, decision)
        return self.status(run)

    def withdraw(self, run: str) -> Status:
        """By its requester; a recorded decision stands."""
        with self.evidence.log.turn(f"run {run}"):
            if self.status(run) == "waiting":
                self._holds(run)
                requester = self.asked(run)[0]["requester"]["persona"]
                with suppress(Refused):
                    self._decided(run, Decision(requester, False))
        return self.status(run)

    def _holds(self, run: str) -> None:
        self.evidence.records(self.graph.get_state(self._config(run)).values["evidence"])

    def _name(self, proposal: Mapping[str, Any]) -> str:
        return hmac.new(self.key, b"\xffrun" + rfc8785.dumps(dict(proposal)), "sha256").hexdigest()

    def _kept(self, run: str) -> dict[str, Any]:
        state = self.graph.get_state(self._config(run)).values
        if self._name(state["proposal"]) != run:
            raise Refused("the kept proposal is not the one this run was named after")
        return state

    def _unchanged(self, state: Mapping[str, Any], signed: str | None) -> None:
        if seen(self.ledger.rebuild(state["proposal"], state["draft"])) != signed:
            raise Refused("the books or the draft changed after the proposal")

    def _decided(self, run: str, decision: Decision) -> None:
        state = self._kept(run)
        self.evidence.decided(state["evidence"], state["proposal"], decision, state["draft"])
        self.graph.invoke(Command(resume=asdict(decision)), self._config(run))

    def resume(self, run: str) -> Status:
        """Posts a stopped run again: only for a ledger that repeats no step."""
        with self.evidence.log.turn(f"run {run}"):
            approved = self._kept(run).get("decision", {})
            if self.status(run) != "stopped" or not approved.get("approved"):
                raise ValueError(f"run {run} did not stop after its approval")
            self.graph.invoke(None, self._config(run))
        return self.status(run)

    def asked(self, run: str) -> tuple[dict[str, Any], str]:
        state = self._kept(run)
        return state["proposal"], state["evidence"]["salt"]

    def proposed_in(self, session: str) -> list[str]:
        """The drafted ones, oldest first."""
        kept = self.checkpointer.list(None, filter={"session": session})
        made = [(k.checkpoint["ts"], k.checkpoint["channel_values"]) for k in kept]
        return list(
            dict.fromkeys(v["run"] for _, v in sorted(made, key=itemgetter(0)) if "evidence" in v)
        )

    def checked(self, run: str, outcome: Outcome) -> None:
        state = self.graph.get_state(self._config(run)).values
        self.evidence.checked(state["evidence"], state["proposal"]["kind"], outcome)

    def why(self, run: str) -> str:
        return self.graph.get_state(self._config(run)).values.get("why", "")

    def status(self, run: str) -> Status:
        snapshot = self.graph.get_state(self._config(run))
        if not snapshot.values:
            raise KeyError(f"no run {run}")
        if snapshot.interrupts:
            return "waiting"
        if snapshot.values.get("posted"):
            return "posted"
        if snapshot.values.get("undone"):
            return "undone"
        if snapshot.values.get("decision", {}).get("approved") is False:
            return "rejected"
        return "stopped"

    @staticmethod
    def _config(run: str) -> Any:
        return {"configurable": {"thread_id": run}}
