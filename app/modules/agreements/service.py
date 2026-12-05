"""Λογική συμφωνιών: τιμές με ιστορικό, κύκλοι προπληρωμής, τιμή ανά συνάντηση."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ai.tools import tool
from app.core import audit
from app.core.money import apply_discount, charge_for_minutes, format_eur, per_hour_equivalent
from app.modules.agreements.models import PAY_MODELS, Agreement, CancellationRule, Rate
from app.modules.directory.models import ClassGroup
from app.modules.directory.service import ValidationError, get_or_create_subject

DEFAULT_RULE_NAME = "Χωρίς χρέωση, αναπλήρωση αν φταίει ο καθηγητής"


def default_cancellation_rule(s: Session) -> CancellationRule:
    rule = s.scalar(select(CancellationRule).where(CancellationRule.name == DEFAULT_RULE_NAME))
    if rule is None:
        rule = CancellationRule(name=DEFAULT_RULE_NAME, charge_pct=0, makeup_if_teacher=True)
        s.add(rule)
        s.flush()
    return rule


@dataclass
class AgreementInput:
    activity_id: int
    pay_model: str
    rate_cents: int
    unit_minutes: int
    valid_from: date
    student_id: int | None = None
    class_group_id: int | None = None
    subject: str | None = None
    delivery_mode: str = "online"
    amount_basis: str = "net"
    cycle_minutes: int | None = None
    discount_pct: int = 0
    pay_day_from: int | None = None
    pay_day_to: int | None = None
    starts_on: date | None = None
    notes: str | None = None


def _validate(data: AgreementInput) -> None:
    if (data.student_id is None) == (data.class_group_id is None):
        raise ValidationError("Η συμφωνία αφορά ή έναν μαθητή ή ένα τμήμα")
    if data.pay_model not in PAY_MODELS:
        raise ValidationError(f"Άγνωστος τρόπος πληρωμής: {data.pay_model}")
    if data.rate_cents < 0:
        raise ValidationError("Η τιμή δεν μπορεί να είναι αρνητική")
    if data.unit_minutes <= 0:
        raise ValidationError("Η μονάδα χρόνου πρέπει να είναι θετική")
    if data.pay_model == "prepaid_cycle" and not data.cycle_minutes:
        raise ValidationError("Η προπληρωμή χρειάζεται μέγεθος κύκλου σε ώρες")
    if not 0 <= data.discount_pct <= 100:
        raise ValidationError("Η έκπτωση πρέπει να είναι από 0 έως 100%")
    if data.pay_model == "monthly_arrears" and not (
            data.pay_day_from and data.pay_day_to
            and 1 <= data.pay_day_from <= data.pay_day_to <= 31):
        raise ValidationError("Για μηνιαία πληρωμή δώσε διάστημα ημερών, π.χ. 8 έως 10")


def create_agreement(s: Session, data: AgreementInput,
                     import_batch_id: int | None = None) -> Agreement:
    _validate(data)
    subj = get_or_create_subject(s, data.subject)
    ag = Agreement(
        activity_id=data.activity_id, student_id=data.student_id,
        class_group_id=data.class_group_id, subject_id=subj.id if subj else None,
        delivery_mode=data.delivery_mode, pay_model=data.pay_model,
        amount_basis=data.amount_basis, unit_minutes=data.unit_minutes,
        cycle_minutes=data.cycle_minutes if data.pay_model == "prepaid_cycle" else None,
        discount_pct=data.discount_pct,
        pay_day_from=data.pay_day_from if data.pay_model == "monthly_arrears" else None,
        pay_day_to=data.pay_day_to if data.pay_model == "monthly_arrears" else None,
        cancellation_rule_id=default_cancellation_rule(s).id,
        starts_on=data.starts_on, notes=data.notes, import_batch_id=import_batch_id,
    )
    ag.rates.append(Rate(amount_cents=data.rate_cents, valid_from=data.valid_from,
                         reason="Αρχική τιμή"))
    s.add(ag)
    s.flush()
    audit.record(s, actor="user", action="agreement.create", entity="agreement",
                 entity_id=ag.id, after=_agreement_dict(ag))
    return ag


def _agreement_dict(ag: Agreement) -> dict:
    return {
        "student_id": ag.student_id, "class_group_id": ag.class_group_id,
        "pay_model": ag.pay_model, "unit_minutes": ag.unit_minutes,
        "cycle_minutes": ag.cycle_minutes, "discount_pct": ag.discount_pct,
        "rates": [(r.valid_from.isoformat(), r.amount_cents) for r in ag.rates],
    }


def rate_on(ag: Agreement, day: date) -> int:
    """Η τιμή που ίσχυε μια συγκεκριμένη μέρα."""
    valid = [r for r in ag.rates if r.valid_from <= day]
    if not valid:
        raise ValidationError(f"Δεν υπάρχει τιμή σε ισχύ στις {day:%d/%m/%Y}")
    return max(valid, key=lambda r: r.valid_from).amount_cents


def current_rate(ag: Agreement, today: date | None = None) -> int | None:
    try:
        return rate_on(ag, today or date.today())
    except ValidationError:
        return None


def change_rate(s: Session, agreement_id: int, new_rate_cents: int, valid_from: date,
                reason: str | None = None) -> Rate:
    """Νέα τιμή από μια ημερομηνία και μετά. Οι παλαιότερες τιμές μένουν ανέγγιχτες."""
    ag = s.get(Agreement, agreement_id)
    if ag is None:
        raise ValidationError("Η συμφωνία δεν βρέθηκε")
    if new_rate_cents < 0:
        raise ValidationError("Η τιμή δεν μπορεί να είναι αρνητική")
    if any(r.valid_from == valid_from for r in ag.rates):
        raise ValidationError("Υπάρχει ήδη τιμή με την ίδια ημερομηνία έναρξης")
    rate = Rate(amount_cents=new_rate_cents, valid_from=valid_from, reason=reason)
    ag.rates.append(rate)
    s.flush()
    audit.record(s, actor="user", action="agreement.change_rate", entity="agreement",
                 entity_id=ag.id, after={"amount_cents": new_rate_cents,
                                         "valid_from": valid_from, "reason": reason})
    return rate


def archive_agreement(s: Session, agreement_id: int) -> Agreement:
    ag = s.get(Agreement, agreement_id)
    if ag is None:
        raise ValidationError("Η συμφωνία δεν βρέθηκε")
    ag.archived_at = datetime.now(UTC)
    audit.record(s, actor="user", action="agreement.archive", entity="agreement",
                 entity_id=ag.id)
    return ag


# ---------- Υπολογισμοί για εμφάνιση ----------

@dataclass
class AgreementSummary:
    rate_cents: int | None
    rate_text: str
    per_hour_cents: int | None
    cycle_text: str | None
    cycle_price_cents: int | None
    meeting_price_cents: int | None


def summarize(ag: Agreement, today: date | None = None) -> AgreementSummary:
    today = today or date.today()
    rate = current_rate(ag, today)
    prefix = ""
    if rate is None:
        upcoming = next((r for r in ag.rates if r.valid_from > today), None)
        if upcoming is None:
            return AgreementSummary(None, "Χωρίς τιμή σε ισχύ", None, None, None, None)
        rate = upcoming.amount_cents
        prefix = f"από {upcoming.valid_from:%d/%m/%Y}: "
    unit = "ώρα" if ag.unit_minutes == 60 else f"{ag.unit_minutes}′"
    rate_text = f"{prefix}{format_eur(rate)} / {unit}"
    if ag.unit_minutes != 60:
        rate_text += f" ({format_eur(per_hour_equivalent(rate, ag.unit_minutes))}/ώρα)"
    cycle_text = cycle_price = meeting_price = None
    if ag.pay_model == "prepaid_cycle" and ag.cycle_minutes:
        full = charge_for_minutes(rate, ag.unit_minutes, ag.cycle_minutes)
        cycle_price = apply_discount(full, ag.discount_pct)
        hours = ag.cycle_minutes / 60
        hours_txt = f"{hours:g}".replace(".", ",")
        cycle_text = f"{hours_txt} ώρες = {format_eur(cycle_price)}"
        if ag.discount_pct:
            cycle_text += f" (αντί {format_eur(full)}, έκπτωση {ag.discount_pct}%)"
    if ag.class_group_id and ag.class_group:
        meeting_price = rate * ag.class_group.units_per_meeting
    return AgreementSummary(rate, rate_text, per_hour_equivalent(rate, ag.unit_minutes),
                            cycle_text, cycle_price, meeting_price)


@tool(level=1)
def agreements_for_student(s: Session, student_id: int,
                           include_archived: bool = False) -> list[Agreement]:
    """Οι συμφωνίες ενός μαθητή (τιμή, τρόπος πληρωμής, κύκλος)."""
    q = select(Agreement).where(Agreement.student_id == student_id)
    if not include_archived:
        q = q.where(Agreement.archived_at.is_(None))
    return list(s.scalars(q.order_by(Agreement.id)))


def agreements_for_group(s: Session, class_group_id: int) -> list[Agreement]:
    return list(s.scalars(select(Agreement).where(Agreement.class_group_id == class_group_id,
                                                  Agreement.archived_at.is_(None))))


def group_by_id(s: Session, group_id: int) -> ClassGroup | None:
    return s.get(ClassGroup, group_id)
