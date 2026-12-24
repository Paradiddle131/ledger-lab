from typing import Any

from agent.model import Reply, ToolCall, Turn


class Saying:
    """A model that plans `calls`, then replies `text`."""

    def __init__(self, text: Any, *calls: str | ToolCall) -> None:
        self.text = text
        self.calls = tuple(ToolCall(call) if isinstance(call, str) else call for call in calls)
        self.asked = 0

    def plan(self, turn: Turn) -> tuple[ToolCall, ...]:
        self.asked += 1
        return self.calls

    def step(self, turn: Turn) -> ToolCall | Reply:
        self.asked += 1
        return Reply(self.text)
