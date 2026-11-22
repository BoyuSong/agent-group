"""Common interface for every AI backend the hub can drive.

An adapter runs one turn: it receives a prompt plus the backend's own session id
(None for a fresh conversation), streams progress events, and returns the final
text together with the session id to resume next time. Adapters never talk to
Discord; the hub owns all presentation.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable, Literal, Protocol


EventKind = Literal["thinking", "tool_use", "tool_result", "text", "warning"]


@dataclass(slots=True)
class AgentEvent:
    kind: EventKind
    content: str = ""
    tool: str = ""
    success: bool | None = None


@dataclass(slots=True)
class TurnRequest:
    prompt: str
    session_id: str | None
    cwd: Path
    images: list[Path] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class TurnResult:
    text: str
    session_id: str | None


class AdapterError(RuntimeError):
    """A turn failed; the message is safe to show to the operator."""


EventSink = Callable[[AgentEvent], Awaitable[None]]


class AgentAdapter(Protocol):
    name: str

    async def run(self, request: TurnRequest, on_event: EventSink) -> TurnResult:
        """Run one turn. Cancellation must terminate the backend process."""
        ...
