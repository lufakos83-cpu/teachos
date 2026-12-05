"""Σελίδες οικονομικών: σύνοψη, αρχικό υπόλοιπο, πληρωμές."""

from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.core.models import User
from app.core.money import MoneyError, format_eur, parse_eur
from app.modules.agreements.models import Agreement
from app.modules.directory.models import Organization
from app.modules.directory.service import ValidationError
from app.modules.finance import service as fin
from app.modules.finance.models import PAYMENT_KINDS, PAYMENT_METHODS
from app.modules.schedule import service as sch
from app.web import current_user, flash, get_db, render

router = APIRouter()


def _today() -> date:
    return sch.local(sch.utc_now()).date()


def _safe_back(value: str | None, default: str) -> str:
    return value if value and value.startswith("/") and not value.startswith("//") else default


def _hours_text(minutes: int | None) -> str:
    if not minutes:
        return ""
    h = minutes / 60
    return f"{h:.0f}" if h == int(h) else f"{h:.1f}".replace(".", ",")


def _parse_hours(text: str | None) -> int | None:
    if text is None or not str(text).strip():
        return None
    try:
        return round(float(str(text).replace(",", ".")) * 60)
    except ValueError as exc:
        raise ValidationError(f"Μη έγκυρες ώρες: {text}") from exc


def chart_data(s: Session, months: int = 6) -> dict:
    """Δεδομένα για το γράφημα εσόδων των τελευταίων μηνών."""
    last = fin.month_key(_today())
    first = fin.add_months(last, -(months - 1))
    rows = fin.income_by_month(s, first, last)
    while len(rows) > 1 and not (rows[0].earned_total or rows[0].received_total):
        rows.pop(0)  # χωρίς κενούς μήνες πριν από την αρχή των δεδομένων
    colors = fin.activity_colors(s)
    peak = max([max(r.earned_total, r.received_total) for r in rows] + [1])
    names = sorted({n for r in rows for n in (*r.earned, *r.received)})
    return {"rows": rows, "peak": peak, "colors": colors, "names": names}


@router.get("/finance", response_class=HTMLResponse)
def finance_home(request: Request, db: Session = Depends(get_db),
                 _u: User = Depends(current_user)):
    now = sch.utc_now()
    balances = [fin.student_balance(db, ag, now) for ag in fin.student_agreements(db)]
    orgs = []
    for org in fin.organizations(db):
        if not fin.org_agreements(db, org):
            continue
        months = fin.org_months(db, org, now)
        orgs.append({"org": org, "months": list(reversed(months))[:4],
                     "needs_start": fin.get_start(db, organization_id=org.id) is None,
                     "bonuses": fin.org_bonuses(db, org)[-3:]})
    return render(request, "finance/index.html", {
        "attention": fin.finance_attention(db, now), "balances": balances, "orgs": orgs,
        "chart": chart_data(db), "local": sch.local, "month": fin.month_key(_today()),
    })


# ---------- Αρχικό υπόλοιπο ----------

@router.get("/finance/start", response_class=HTMLResponse)
def start_form(request: Request, db: Session = Depends(get_db),
               _u: User = Depends(current_user)):
    today = _today()
    students = []
    for ag in fin.student_agreements(db):
        st = fin.get_start(db, agreement_id=ag.id)
        students.append({
            "ag": ag, "start": st, "prepaid": ag.pay_model == "prepaid_cycle",
            "from": (st.from_date if st else today).isoformat(),
            "hours": _hours_text(st.opening_minutes) if st else "",
            "owed": format_eur(st.opening_cents).replace(" €", "") if st and st.opening_cents
            else "",
            "cycle": _hours_text(ag.cycle_minutes),
        })
    orgs = []
    for org in fin.organizations(db):
        if not fin.org_agreements(db, org):
            continue
        st = fin.get_start(db, organization_id=org.id)
        orgs.append({"org": org, "start": st,
                     "month": fin.month_key(st.from_date) if st else fin.month_key(today)})
    return render(request, "finance/start.html", {"students": students, "orgs": orgs,
                                                   "today": today.isoformat()})


@router.post("/finance/start")
async def start_save(request: Request, db: Session = Depends(get_db),
                     _u: User = Depends(current_user)):
    form = await request.form()
    saved = 0
    try:
        for ag in fin.student_agreements(db):
            if form.get(f"use_{ag.id}") != "on":
                continue
            from_date = date.fromisoformat(form.get(f"from_{ag.id}") or _today().isoformat())
            minutes = cents = 0
            if ag.pay_model == "prepaid_cycle":
                minutes = _parse_hours(form.get(f"hours_{ag.id}")) or 0
            else:
                owed = (form.get(f"owed_{ag.id}") or "").strip()
                cents = parse_eur(owed) if owed else 0
            st = fin.get_start(db, agreement_id=ag.id)
            if st and (st.from_date, st.opening_minutes, st.opening_cents) == (
                    from_date, minutes, cents):
                continue
            fin.set_start(db, agreement_id=ag.id, from_date=from_date,
                          opening_minutes=minutes, opening_cents=cents)
            saved += 1
        for org in fin.organizations(db):
            value = form.get(f"org_{org.id}")
            if form.get(f"orguse_{org.id}") != "on" or not value:
                continue
            from_date = fin.month_first(value)
            st = fin.get_start(db, organization_id=org.id)
            if st and st.from_date == from_date:
                continue
            fin.set_start(db, organization_id=org.id, from_date=from_date)
            saved += 1
        db.commit()
    except (ValidationError, MoneyError, ValueError) as exc:
        db.rollback()
        flash(request, f"Δεν αποθηκεύτηκε: {exc}")
        return RedirectResponse("/finance/start", status_code=303)
    flash(request, f"Αποθηκεύτηκαν {saved} αρχικά υπόλοιπα." if saved
          else "Δεν υπήρξε καμία αλλαγή.")
    return RedirectResponse("/finance", status_code=303)


# ---------- Πληρωμές ----------

def _payment_context(db: Session, agreement: int | None, org: int | None,
                     period: str | None) -> dict:
    today = _today()
    ctx: dict = {"kinds": PAYMENT_KINDS, "methods": PAYMENT_METHODS,
                 "today": today.isoformat(), "agreement": None, "org": None, "form": {}}
    if agreement:
        ag = db.get(Agreement, agreement)
        if ag is None or ag.student_id is None:
            raise HTTPException(404, "Η συμφωνία δεν βρέθηκε")
        bal = fin.student_balance(db, ag)
        ctx.update(agreement=ag, balance=bal, form={
            "amount": format_eur(bal.due_amount_cents).replace(" €", "")
            if bal.due_amount_cents > 0 else "",
            "hours": _hours_text(ag.cycle_minutes) if ag.pay_model == "prepaid_cycle" else "",
            "method": "cash", "paid_on": today.isoformat(), "kind": "lesson"})
        ctx["back"] = f"/students/{ag.student_id}"
    elif org:
        o = db.get(Organization, org)
        if o is None:
            raise HTTPException(404, "Ο οργανισμός δεν βρέθηκε")
        months = fin.org_months(db, o)
        unpaid = [m for m in months if m.status != "paid" and m.status != "open"]
        chosen = next((m for m in months if m.key == period), None) or \
            (unpaid[0] if unpaid else None)
        ctx.update(org=o, months=months, form={
            "period": chosen.key if chosen else fin.month_key(today),
            "amount": format_eur(chosen.remaining_cents).replace(" €", "")
            if chosen and chosen.remaining_cents else "",
            "method": "bank", "paid_on": today.isoformat(), "kind": "lesson",
            "settles": "on"})
        ctx["back"] = "/finance"
    else:
        raise HTTPException(400, "Λείπει μαθητής ή οργανισμός")
    return ctx


@router.get("/payments/new", response_class=HTMLResponse)
def payment_form(request: Request, agreement: int | None = None, org: int | None = None,
                 period: str | None = None, back: str | None = None,
                 db: Session = Depends(get_db), _u: User = Depends(current_user)):
    ctx = _payment_context(db, agreement, org, period)
    ctx["back"] = _safe_back(back, ctx["back"])
    ctx["error"] = None
    return render(request, "finance/payment_form.html", ctx)


@router.post("/payments/new", response_class=HTMLResponse)
async def payment_create(request: Request, db: Session = Depends(get_db),
                         _u: User = Depends(current_user)):
    form = dict(await request.form())
    agreement = int(form["agreement"]) if form.get("agreement") else None
    org = int(form["org"]) if form.get("org") else None
    back = _safe_back(form.get("back"), "/finance")
    try:
        ag = db.get(Agreement, agreement) if agreement else None
        p = fin.record_payment(
            db, amount_cents=parse_eur(form.get("amount", "")),
            paid_on=date.fromisoformat(form.get("paid_on") or _today().isoformat()),
            student_id=ag.student_id if ag else None, organization_id=org,
            agreement_id=agreement, kind=form.get("kind", "lesson"),
            period=form.get("period") or None if org else None,
            settles_period=form.get("settles") == "on",
            minutes_purchased=_parse_hours(form.get("hours")),
            method=form.get("method", "bank"), notes=form.get("notes"))
        db.commit()
    except (ValidationError, MoneyError, ValueError) as exc:
        db.rollback()
        ctx = _payment_context(db, agreement, org, form.get("period"))
        ctx.update(form=form, error=str(exc), back=back)
        return render(request, "finance/payment_form.html", ctx, status_code=422)
    flash(request, f"Η πληρωμή {format_eur(p.amount_cents)} από {p.payer_name} "
                   "καταχωρίστηκε.")
    return RedirectResponse(back, status_code=303)


@router.post("/payments/{payment_id}/void")
async def payment_void(request: Request, payment_id: int, db: Session = Depends(get_db),
                       _u: User = Depends(current_user)):
    form = await request.form()
    back = _safe_back(form.get("back"), "/finance/payments")
    try:
        fin.void_payment(db, payment_id, form.get("reason", ""))
        db.commit()
        flash(request, "Η πληρωμή ακυρώθηκε. Μένει στο ιστορικό ως ακυρωμένη.")
    except ValidationError as exc:
        db.rollback()
        flash(request, str(exc))
    return RedirectResponse(back, status_code=303)


@router.get("/finance/payments", response_class=HTMLResponse)
def payments_list(request: Request, month: str | None = None, db: Session = Depends(get_db),
                  _u: User = Depends(current_user)):
    key = month or fin.month_key(_today())
    try:
        fin.month_first(key)
    except ValueError:
        key = fin.month_key(_today())
    payments = fin.payments_in_month(db, key)
    return render(request, "finance/payments.html", {
        "payments": payments, "key": key, "label": fin.month_label(key),
        "prev": fin.add_months(key, -1), "next": fin.add_months(key, 1),
        "total": sum(p.amount_cents for p in payments if p.voided_at is None),
    })
