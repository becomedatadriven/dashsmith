"""Agent conversations kept as documents, and one turn run on them."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import aclosing
from dataclasses import asdict, dataclass, field, replace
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
            user = Message("user", prompt, _now())
            with_user = replace(conversation, messages=[*conversation.messages, user], updated_at=user.at)
            try:
                self.save(with_user)
            except Exception as exc:  # noqa: BLE001 - reported to the consumer as Failed
                yield Failed(f"the message could not be saved: {exc}")
                return
            conversation.messages.append(user)
            conversation.updated_at = user.at
            turn = Turn(system, prompt, images, tools, conversation.state, dict(options or {}))
            ran: list[dict[str, Any]] = []
            ended = False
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
                            records = [{k: v for k, v in r.items() if k != "done"} for r in ran]
                            reply = Message("assistant", event.text, _now(), records)
                            done = replace(
                                conversation,
                                messages=[*conversation.messages, reply],
                                state=event.state,
                                updated_at=reply.at,
                            )
                            try:
                                self.save(done)
                            except Exception as exc:  # noqa: BLE001 - reported to the consumer as Failed
                                event = Failed(f"the reply could not be saved: {exc}")
                            else:
                                conversation.messages.append(reply)
                                conversation.state = event.state
                                conversation.updated_at = reply.at
                        if isinstance(event, (Finished, Failed)):
                            ended = True
                        yield event
                        if ended:
                            break
            except Exception as exc:  # noqa: BLE001 - a harness failure is reported to the consumer as Failed
                if not ended:
                    ended = True
                    yield Failed(f"{type(exc).__name__}: {exc}")
            if not ended:
                yield Failed("the agent ended without a reply")
        finally:
            self._running.discard(conversation.id)
