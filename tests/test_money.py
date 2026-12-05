"""Τα πραγματικά σενάρια χρεώσεων του Κωνσταντίνου."""

import pytest

from app.core.money import (
    MoneyError,
    apply_discount,
    charge_for_minutes,
    format_eur,
    parse_eur,
    per_hour_equivalent,
)


@pytest.mark.parametrize(
    ("rate", "unit", "minutes", "expected"),
    [
        (2500, 60, 60, 2500),   # online 1 ώρα
        (2500, 60, 90, 3750),   # online 1,5 ώρα
        (2500, 60, 120, 5000),  # online 2 ώρες
        (1500, 60, 60, 1500),   # ο μαθητής με 15 €
        (1700, 45, 45, 1700),   # Κολλέγιο, μία διδακτική ώρα
        (1700, 45, 90, 3400),   # Κολλέγιο, δύο διδακτικές ώρες
        (1300, 45, 135, 3900),  # ΙΕΚ, τρεις διδακτικές ώρες
        (3500, 60, 90, 5250),   # Κύπρος, 90 λεπτά την εβδομάδα
        (2000, 60, 480, 16000), # το παράδειγμα της αρχικής περιγραφής: 8 ώρες × 20 €
    ],
)
def test_charge_for_minutes(rate, unit, minutes, expected):
    assert charge_for_minutes(rate, unit, minutes) == expected


def test_original_example_balance():
    # 20 €/ώρα, 8 ώρες, πλήρωσε 100 € -> εκκρεμότητα 60 €
    owed = charge_for_minutes(2000, 60, 8 * 60)
    assert owed - parse_eur("100") == 6000


def test_package_with_discount():
    # 12 ώρες × 25 € = 300 €, με 10% έκπτωση = 270 €
    full = charge_for_minutes(2500, 60, 12 * 60)
    assert full == 30000
    assert apply_discount(full, 10) == 27000


def test_per_hour_equivalent():
    assert per_hour_equivalent(1700, 45) == 2267
    assert per_hour_equivalent(1300, 45) == 1733
    assert per_hour_equivalent(2500, 60) == 2500


def test_rounding_half_up():
    # 13 € ανά 45' για 50' = 14,444... -> 14,44 €
    assert charge_for_minutes(1300, 45, 50) == 1444
    # 17 € ανά 45' για 10' = 3,7777... -> 3,78 €
    assert charge_for_minutes(1700, 45, 10) == 378


@pytest.mark.parametrize(
    ("text", "cents"),
    [("37,50", 3750), ("37.50", 3750), ("37,50 €", 3750), ("1.234,56", 123456), ("25", 2500)],
)
def test_parse_eur(text, cents):
    assert parse_eur(text) == cents


@pytest.mark.parametrize("bad", ["", "abc", "1,234", "12,345 €"])
def test_parse_eur_rejects(bad):
    with pytest.raises(MoneyError):
        parse_eur(bad)


def test_format_eur():
    assert format_eur(3750) == "37,50 €"
    assert format_eur(123456) == "1.234,56 €"
    assert format_eur(-500) == "-5,00 €"


def test_invalid_inputs():
    with pytest.raises(MoneyError):
        charge_for_minutes(2500, 0, 60)
    with pytest.raises(MoneyError):
        apply_discount(30000, 120)
