"""Το κοινό interface όλων των AI providers.

Στο MVP υπάρχει μόνο ο NullProvider. Στη φάση 2 προστίθεται ο OllamaProvider
(και αργότερα, αν χρειαστεί, άλλος) χωρίς αλλαγή στον υπόλοιπο κώδικα.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class ChatMessage:
    role: str  # system | user | assistant | tool
    content: str
    tool_name: str | None = None


@dataclass
class ToolCall:
    name: str
    arguments: dict[str, Any]


@dataclass
class ChatResult:
    text: str
    tool_calls: list[ToolCall] = field(default_factory=list)


class AIProvider(Protocol):
    name: str

    def available(self) -> bool: ...

    def chat(self, messages: list[ChatMessage], tools: list[dict[str, Any]]) -> ChatResult: ...
