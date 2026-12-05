"""Μητρώο εργαλείων του μελλοντικού agent.

Οι συναρτήσεις service που θα είναι διαθέσιμες στον agent δηλώνονται με
@tool(level=...). Στο MVP το μητρώο απλώς γεμίζει, κανείς δεν το καλεί.

Επίπεδα αυτονομίας (όπως συμφωνήθηκαν):
1 ελεύθερη εκτέλεση (μόνο ανάγνωση)
2 πρόχειρα
3 εκτέλεση με επιβεβαίωση
4 αυστηρός οικονομικός έλεγχος (ρητή επιβεβαίωση + πλήρης καταγραφή)
Η οριστική διαγραφή δεν είναι ποτέ εργαλείο.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from dataclasses import dataclass

LEVELS = {1: "read", 2: "draft", 3: "confirm", 4: "strict"}


@dataclass(frozen=True)
class ToolSpec:
    name: str
    level: int
    description: str
    func: Callable

    @property
    def needs_confirmation(self) -> bool:
        return self.level >= 3


_REGISTRY: dict[str, ToolSpec] = {}


def tool(level: int, name: str | None = None) -> Callable[[Callable], Callable]:
    if level not in LEVELS:
        raise ValueError(f"Άγνωστο επίπεδο αυτονομίας: {level}")

    def decorator(func: Callable) -> Callable:
        tool_name = name or func.__name__
        if tool_name in _REGISTRY:
            raise ValueError(f"Το εργαλείο '{tool_name}' έχει ήδη δηλωθεί")
        doc = inspect.getdoc(func) or ""
        _REGISTRY[tool_name] = ToolSpec(tool_name, level, doc.split("\n")[0], func)
        return func

    return decorator


def registry() -> dict[str, ToolSpec]:
    return dict(_REGISTRY)
