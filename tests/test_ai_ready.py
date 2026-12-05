"""Η υποδομή AI υπάρχει, αλλά είναι ανενεργή στο MVP."""

import pytest

from app.ai.providers.null import NullProvider, get_provider
from app.ai.tools import registry, tool


def test_null_provider_is_default_and_inactive():
    p = get_provider("null")
    assert isinstance(p, NullProvider)
    assert not p.available()


def test_unknown_provider_rejected():
    with pytest.raises(ValueError):
        get_provider("ollama")  # έρχεται στη φάση 2


def test_tool_registry_levels():
    @tool(level=4, name="test_record_payment")
    def record_payment(amount_cents: int) -> None:
        """Καταχώριση πληρωμής."""

    spec = registry()["test_record_payment"]
    assert spec.needs_confirmation
    assert spec.description == "Καταχώριση πληρωμής."
    with pytest.raises(ValueError):
        tool(level=5)
