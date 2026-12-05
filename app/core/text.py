"""Κανονικοποίηση ελληνικού κειμένου για αναζήτηση: πεζά και χωρίς τόνους."""

from __future__ import annotations

import unicodedata


def fold(text: str | None) -> str:
    if text is None:
        return ""
    decomposed = unicodedata.normalize("NFD", str(text).casefold())
    stripped = "".join(c for c in decomposed if unicodedata.category(c) != "Mn")
    return stripped.replace("ς", "σ").strip()
