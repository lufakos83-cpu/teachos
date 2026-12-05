from __future__ import annotations

from typing import Any

from app.ai.providers.base import ChatMessage, ChatResult


class NullProvider:
    """Provider του MVP: δεν υπάρχει AI. Η εφαρμογή λειτουργεί κανονικά χωρίς αυτό."""

    name = "null"

    def available(self) -> bool:
        return False

    def chat(self, messages: list[ChatMessage], tools: list[dict[str, Any]]) -> ChatResult:
        return ChatResult(text="Ο AI βοηθός δεν είναι ενεργός σε αυτή την έκδοση.")


def get_provider(name: str):
    if name == "null":
        return NullProvider()
    raise ValueError(f"Ο provider '{name}' δεν είναι ακόμη διαθέσιμος")
