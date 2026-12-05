"""Χρήματα και χρεώσεις χρόνου.

Κανόνας: όλα τα ποσά είναι ακέραια λεπτά του ευρώ (int). Ποτέ float.
Οι υπολογισμοί με κλάσματα γίνονται με Decimal και στρογγυλοποίηση
μισού λεπτού προς τα πάνω (ROUND_HALF_UP), όπως στη λογιστική πράξη.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation


class MoneyError(ValueError):
    pass


def _to_cents(value: Decimal) -> int:
    return int(value.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def parse_eur(text: str) -> int:
    """'37,50' ή '37.50' ή '37,50 €' -> 3750 λεπτά."""
    cleaned = text.replace("€", "").replace(" ", "").replace(" ", "")
    if not cleaned:
        raise MoneyError("Κενό ποσό")
    if "," in cleaned and "." in cleaned:
        # ελληνική μορφή χιλιάδων: 1.234,56
        cleaned = cleaned.replace(".", "").replace(",", ".")
    else:
        cleaned = cleaned.replace(",", ".")
    try:
        amount = Decimal(cleaned)
    except InvalidOperation as exc:
        raise MoneyError(f"Μη έγκυρο ποσό: {text!r}") from exc
    if amount.as_tuple().exponent < -2:
        raise MoneyError(f"Πάνω από δύο δεκαδικά: {text!r}")
    return _to_cents(amount * 100)


def format_eur(cents: int) -> str:
    """3750 -> '37,50 €', 123456 -> '1.234,56 €'."""
    sign = "-" if cents < 0 else ""
    euros, rest = divmod(abs(cents), 100)
    euros_txt = f"{euros:,}".replace(",", ".")
    return f"{sign}{euros_txt},{rest:02d} €"


def charge_for_minutes(rate_cents: int, unit_minutes: int, minutes: int) -> int:
    """Αξία μαθήματος για `minutes` λεπτά, με τιμή `rate_cents` ανά `unit_minutes`.

    Παραδείγματα: 25 €/60' για 90' -> 37,50 €. 17 €/45' για 90' -> 34,00 €.
    """
    if unit_minutes <= 0:
        raise MoneyError("Η μονάδα χρόνου πρέπει να είναι θετική")
    if minutes < 0 or rate_cents < 0:
        raise MoneyError("Αρνητικά λεπτά ή τιμή")
    return _to_cents(Decimal(rate_cents) * Decimal(minutes) / Decimal(unit_minutes))


def apply_discount(cents: int, percent: Decimal | int | str) -> int:
    """Τιμή μετά από έκπτωση: 300 € με 10% -> 270 €."""
    pct = Decimal(str(percent))
    if not Decimal(0) <= pct <= Decimal(100):
        raise MoneyError("Η έκπτωση πρέπει να είναι από 0 έως 100%")
    return _to_cents(Decimal(cents) * (Decimal(100) - pct) / Decimal(100))


def per_hour_equivalent(rate_cents: int, unit_minutes: int) -> int:
    """Αναγωγή σε 60 λεπτά, για σύγκριση δραστηριοτήτων: 17 €/45' -> 22,67 €."""
    return charge_for_minutes(rate_cents, unit_minutes, 60)
