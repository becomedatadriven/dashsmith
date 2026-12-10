"""Agent conversations kept as documents, and one turn run on them."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import aclosing
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from dashsmith.agents.base import (
    Agent,
    Event,
    Failed,
    Finished,
    Image,
    Tool,
    ToolFinished,
    ToolStarted,
    Turn,
)
from dashsmith.docs import DocStore


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass
class Message:
    role: Literal["user", "assistant"]
    text: str
    at: str  # UTC ISO 8601
    tools: list[dict[str, Any]] = field(default_factory=list)  # [{"name", "input", "is_error"}] on an assistant message


@dataclass
class Conversation:
    id: str  # the document key; the caller chooses it
    owner: str | None
    created_at: str
    updated_at: str
    messages: list[Message]
    state: dict[str, Any] | None = None  # the harness's last Finished.state
    meta: dict[str, Any] = field(default_factory=dict)  # free for the caller


class Conversations:
    """Conversations by id in a DocStore. One turn at a time runs per id."""

    KIND = "conversation"

    def __init__(self, store: DocStore):
        self.store = store
        self._running: set[str] = set()
        self._guard = asyncio.Lock()

    def get(self, id: str) -> Conversation | None:
        body = self.store.get(self.KIND, id)
        if body is None:
            return None
        messages = [Message(**m) for m in body.pop("messages")]
        return Conversation(messages=messages, **body)

    def save(self, conversation: Conversation) -> None:
        self.store.put(self.KIND, conversation.id, asdict(conversation))

    def delete(self, id: str) -> None:
        self.store.delete(self.KIND, id)

    def list(self, prefix: str = "") -> list[tuple[str, str]]:
        """The (id, updated_at) of the conversations whose id starts with `prefix`, last written first."""
        return self.store.list(self.KIND, prefix)

    async def run_turn(
        self,
        agent: Agent,
        conversation: Conversation,
        *,
        system: str,
        prompt: str,
        images: tuple[Image, ...] = (),
        tools: tuple[Tool, ...] = (),
        options: dict[str, Any] | None = None,
    ) -> AsyncIterator[Event]:
        """Save the user message, run the agent and re-yield its events. A Finished event saves the assistant
        message (its text and the tools it ran) and the new state; a Failed event, an exception from the harness
        or a consumer that stops early leaves only the user message saved."""
        async with self._guard:
            if conversation.id in self._running:
                busy = True
            else:
                busy = False
                self._running.add(conversation.id)
        if busy:
            yield Failed("a reply is already being written")
            return
        try:
            conversation.messages.append(Message("user", prompt, _now()))
            conversation.updated_at = _now()
            self.save(conversation)
            turn = Turn(system, prompt, images, tools, conversation.state, dict(options or {}))
            ran: list[dict[str, Any]] = []
            try:
                async with aclosing(agent.run(turn)) as events:
                    async for event in events:
                        if isinstance(event, ToolStarted):
                            ran.append({"name": event.name, "input": event.input, "is_error": False})
                        elif isinstance(event, ToolFinished):
                            pending = next((r for r in ran if r["name"] == event.name and "done" not in r), None)
                            if pending is not None:
                                pending["is_error"] = event.is_error
                                pending["done"] = True
                        elif isinstance(event, Finished):
                            for record in ran:
                                record.pop("done", None)
                            conversation.messages.append(Message("assistant", event.text, _now(), ran))
                            conversation.state = event.state
                            conversation.updated_at = _now()
                            self.save(conversation)
                        yield event
            except Exception as exc:  # noqa: BLE001 - a harness failure is reported to the consumer as Failed
                yield Failed(f"{type(exc).__name__}: {exc}")
        finally:
            self._running.discard(conversation.id)
