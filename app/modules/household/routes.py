"""Σελίδες προσωπικών οικονομικών."""

from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from app.core.models import User
from app.modules.finance import service as fin
from app.modules.household import service as hh
from app.modules.household.models import FREQUENCIES
from app.web import current_user, flash, get_db, render

router = APIRouter()


def _date(v: str | None) -> date | None:
    return date.fromisoformat(v) if v else None


def _int(v: str | None) -> int | None:
    return int(v) if v and str(v).isdigit() else None


def _back(form, default: str = "/budget") -> str:  # noqa: ANN001
    b = form.get("back") or default
    return b if b.startswith("/") and not b.startswith("//") else default


def _periods(db: Session, key: str) -> list[str]:
    """Μήνες για την καταχώριση εσόδου: από την αρχή του παλιότερου σταθερού εσόδου
    (έως 12 μήνες πίσω) μέχρι τον επόμενο μήνα."""
    starts = [i.start_month for i in hh.recurring(db, "income")]
    first = max(min(starts) if starts else key, fin.add_months(key, -12))
    out, k = [], first
    while k <= fin.add_months(key, 1):
        out.append(k)
        k = fin.add_months(k, 1)
    return out


@router.get("/budget", response_class=HTMLResponse)
def budget(request: Request, m: str | None = None, db: Session = Depends(get_db),
           _u: User = Depends(current_user)):
    try:
        key = m if m else None
        if key:
            fin.month_first(key)
    except ValueError:
        key = None
    plan = hh.month_plan(db, key)
    db.commit()  # τυχόν προεπιλεγμένες κατηγορίες
    cats = hh.by_category(plan)
    return render(request, "household/budget.html", {
        "plan": plan, "cats": cats, "cat_max": max((c[2] for c in cats), default=0),
        "prev": fin.add_months(plan.key, -1), "next": fin.add_months(plan.key, 1),
        "expense_cats": hh.categories(db, "expense"), "income_cats": hh.categories(db, "income"),
        "income_items": hh.recurring(db, "income"),
        "period_choices": _periods(db, plan.key),
        "today": plan.today.isoformat()})


@router.post("/budget/pay")
async def pay(request: Request, db: Session = Depends(get_db), _u: User = Depends(current_user)):
    form = await request.form()
    try:
        hh.add_transaction(db, kind="expense", amount=form.get("amount", ""),
                           on_date=_date(form.get("on_date")),
                           recurring_id=_int(form.get("recurring_id")), period=form.get("period"))
        db.commit()
        flash(request, "Καταχωρίστηκε.")
    except (hh.BudgetError, ValueError) as exc:
        db.rollback()
        flash(request, str(exc))
    return RedirectResponse(_back(form), status_code=303)


@router.post("/budget/tx")
async def add_tx(request: Request, db: Session = Depends(get_db),
                 _u: User = Depends(current_user)):
    form = await request.form()
    try:
        hh.add_transaction(db, kind=form.get("kind", "expense"), amount=form.get("amount", ""),
                           on_date=_date(form.get("on_date")),
                           category_id=_int(form.get("category_id")),
                           description=form.get("description"))
        db.commit()
        flash(request, "Καταχωρίστηκε.")
    except (hh.BudgetError, ValueError) as exc:
        db.rollback()
        flash(request, str(exc))
    return RedirectResponse(_back(form), status_code=303)


@router.post("/budget/tx/{tx_id}/void")
async def void_tx(request: Request, tx_id: int, db: Session = Depends(get_db),
                  _u: User = Depends(current_user)):
    form = await request.form()
    hh.void_transaction(db, tx_id)
    db.commit()
    flash(request, "Η κίνηση ακυρώθηκε.")
    return RedirectResponse(_back(form), status_code=303)


@router.get("/budget/setup", response_class=HTMLResponse)
def setup(request: Request, edit: int | None = None, db: Session = Depends(get_db),
          _u: User = Depends(current_user)):
    items = hh.recurring(db)
    db.commit()
    return render(request, "household/setup.html", {
        "items": items, "edit": next((i for i in items if i.id == edit), None),
        "expense_cats": hh.categories(db, "expense"), "income_cats": hh.categories(db, "income"),
        "freqs": FREQUENCIES, "this_month": fin.month_key(hh._today()),
        "savings": int(hh.sch.get_setting(db, hh.SAVINGS_KEY, "0") or 0),
        "claude_on": hh.claude_can_read(db)})


@router.post("/budget/recurring")
async def save_recurring(request: Request, db: Session = Depends(get_db),
                         _u: User = Depends(current_user)):
    form = await request.form()
    try:
        hh.save_recurring(
            db, _int(form.get("id")), kind=form.get("kind", "expense"), name=form.get("name", ""),
            amount=form.get("amount", ""), category_id=_int(form.get("category_id")),
            every_months=int(form.get("every_months") or 1), due_day=int(form.get("due_day") or 1),
            start_month=form.get("start_month") or fin.month_key(hh._today()),
            end_month=form.get("end_month") or None, variable=bool(form.get("variable")),
            reliable=not form.get("unreliable"), notes=form.get("notes"))
        db.commit()
        flash(request, "Αποθηκεύτηκε.")
    except (hh.BudgetError, ValueError) as exc:
        db.rollback()
        flash(request, str(exc))
    return RedirectResponse("/budget/setup", status_code=303)


@router.post("/budget/recurring/{item_id}/archive")
def archive_recurring(request: Request, item_id: int, db: Session = Depends(get_db),
                      _u: User = Depends(current_user)):
    hh.archive_recurring(db, item_id)
    db.commit()
    flash(request, "Αφαιρέθηκε. Οι παλιές πληρωμές του μένουν στο ιστορικό.")
    return RedirectResponse("/budget/setup", status_code=303)


@router.post("/budget/categories")
async def add_category(request: Request, db: Session = Depends(get_db),
                       _u: User = Depends(current_user)):
    form = await request.form()
    try:
        hh.add_category(db, form.get("name", ""), form.get("kind", "expense"))
        db.commit()
    except hh.BudgetError as exc:
        flash(request, str(exc))
    return RedirectResponse("/budget/setup", status_code=303)


@router.post("/budget/savings")
async def savings(request: Request, db: Session = Depends(get_db),
                  _u: User = Depends(current_user)):
    form = await request.form()
    try:
        hh.set_savings_target(db, form.get("amount", ""))
        db.commit()
        flash(request, "Ο στόχος αποταμίευσης αποθηκεύτηκε.")
    except hh.BudgetError as exc:
        flash(request, str(exc))
    return RedirectResponse("/budget/setup", status_code=303)


# ---------------- Πίνακας μήνα ----------------

@router.get("/budget/sheet", response_class=HTMLResponse)
def sheet(request: Request, m: str | None = None, db: Session = Depends(get_db),
          _u: User = Depends(current_user)):
    key = m or fin.month_key(hh._today())
    try:
        fin.month_first(key)
    except ValueError:
        key = fin.month_key(hh._today())
    sh = hh.month_sheet(db, key)
    db.commit()
    return render(request, "household/sheet.html", {
        "sh": sh, "prev": fin.add_months(key, -1), "next": fin.add_months(key, 1),
        "rows": max(len(sh.incomes), len(sh.expenses))})


# ---------------- Εισαγωγή από Excel ----------------

_UPLOADS: dict[str, tuple[float, bytes]] = {}  # προσωρινά στη μνήμη, ξεκλειδωμένα, 15 λεπτά


def _keep(data: bytes) -> str:
    import secrets
    import time

    now = time.time()
    for k in [k for k, (t, _d) in _UPLOADS.items() if now - t > 900]:
        _UPLOADS.pop(k, None)
    token = secrets.token_urlsafe(16)
    _UPLOADS[token] = (now, data)
    return token


@router.get("/budget/import", response_class=HTMLResponse)
def import_form(request: Request, db: Session = Depends(get_db),
                _u: User = Depends(current_user)):
    from app.modules.household import importer

    return render(request, "household/import.html", {"step": "upload",
                                                       "done": importer.imported(db)})


@router.post("/budget/import/undo")
def import_undo(request: Request, db: Session = Depends(get_db),
                _u: User = Depends(current_user)):
    from app.modules.household import importer

    res = importer.undo(db)
    db.commit()
    flash(request, f"Αναιρέθηκε η εισαγωγή: {res.items} σταθερά και {res.transactions} "
                   "πληρωμές αφαιρέθηκαν.")
    return RedirectResponse("/budget/import", status_code=303)


@router.post("/budget/reset")
async def budget_reset(request: Request, db: Session = Depends(get_db),
                       _u: User = Depends(current_user)):
    from app.modules.household import importer

    form = await request.form()
    if form.get("confirm") != "ΜΗΔΕΝΙΣΜΟΣ":
        flash(request, "Για μηδενισμό γράψε ΜΗΔΕΝΙΣΜΟΣ στο πεδίο.")
        return RedirectResponse("/budget/import", status_code=303)
    res = importer.reset_all(db)
    db.commit()
    flash(request, f"Μηδενίστηκαν τα προσωπικά οικονομικά: {res.items} σταθερά και "
                   f"{res.transactions} κινήσεις. Τα μαθήματα δεν άλλαξαν.")
    return RedirectResponse("/budget/import", status_code=303)


@router.post("/budget/import", response_class=HTMLResponse)
async def import_upload(request: Request, db: Session = Depends(get_db),
                        _u: User = Depends(current_user)):
    from app.modules.household import importer

    form = await request.form()
    upload = form.get("file")
    if upload is None or not hasattr(upload, "read"):
        flash(request, "Διάλεξε αρχείο Excel.")
        return RedirectResponse("/budget/import", status_code=303)
    raw = await upload.read()
    try:
        data = importer.decrypt(raw, form.get("password") or None)
        months, skipped = importer.read_workbook(data)
    except importer.ImportError_ as exc:
        return render(request, "household/import.html", {
            "step": "upload", "error": str(exc), "done": importer.imported(db)})
    return render(request, "household/import.html", {
        "step": "months", "token": _keep(data), "months": months, "skipped": skipped,
        "latest": importer.default_month(months)})


@router.post("/budget/import/months", response_class=HTMLResponse)
async def import_months(request: Request, db: Session = Depends(get_db),
                        _u: User = Depends(current_user)):
    from app.modules.household import importer

    form = await request.form()
    token = form.get("token", "")
    entry = _UPLOADS.get(token)
    if entry is None:
        flash(request, "Η προεπισκόπηση έληξε. Ανέβασε ξανά το αρχείο.")
        return RedirectResponse("/budget/import", status_code=303)
    only = form.getlist("months")
    try:
        pv = importer.preview(db, entry[1], only=only)
    except importer.ImportError_ as exc:
        flash(request, str(exc))
        return RedirectResponse("/budget/import", status_code=303)
    db.commit()
    return render(request, "household/import.html", {
        "step": "names", "pv": pv, "token": token, "only": only,
        "cats_exp": hh.categories(db, "expense"), "cats_inc": hh.categories(db, "income")})


@router.post("/budget/import/commit")
async def import_commit(request: Request, db: Session = Depends(get_db),
                        _u: User = Depends(current_user)):
    from app.modules.household import importer

    form = await request.form()
    entry = _UPLOADS.pop(form.get("token", ""), None)
    if entry is None:
        flash(request, "Η προεπισκόπηση έληξε. Ανέβασε ξανά το αρχείο.")
        return RedirectResponse("/budget/import", status_code=303)
    choices = {k[2:]: v for k, v in form.items() if k.startswith("a:")}
    cats = {k[2:]: v for k, v in form.items() if k.startswith("c:")}
    res = importer.commit(db, entry[1], None, choices, cats, only=form.getlist("months"))
    db.commit()
    flash(request, f"Έγινε: {res.created} νέα σταθερά, {res.transactions} πληρωμές"
                   + (f", {res.already} υπήρχαν ήδη" if res.already else "") + ".")
    return RedirectResponse("/budget/sheet", status_code=303)


# ---------------- Λεπτομέρειες γραμμής ----------------

def _cents_or_none(v: str | None) -> int | None:
    v = (v or "").strip()
    return hh.parse_cents(v) if v else None


@router.get("/budget/line/{item_id}/{key}", response_class=HTMLResponse)
def line_page(request: Request, item_id: int, key: str, db: Session = Depends(get_db),
              _u: User = Depends(current_user)):
    from fastapi import HTTPException

    from app.modules.household.models import RecurringItem

    item = db.get(RecurringItem, item_id)
    try:
        fin.month_first(key)
    except ValueError as exc:
        raise HTTPException(404) from exc
    if item is None:
        raise HTTPException(404)
    ln = hh.make_line(db, item, key, hh._today())
    return render(request, "household/line.html", {
        "ln": ln, "item": item, "key": key, "payments": hh.line_payments(db, item_id, key),
        "today": hh._today().isoformat(), "prev": fin.add_months(key, -1),
        "next": fin.add_months(key, 1)})


@router.post("/budget/line/{item_id}/{key}/amount")
async def line_amount(request: Request, item_id: int, key: str, db: Session = Depends(get_db),
                      _u: User = Depends(current_user)):
    form = await request.form()
    try:
        action = form.get("action")
        if action == "reset":
            hh.set_month_amount(db, item_id, key, None)
        elif action == "na":
            hh.set_month_amount(db, item_id, key, 0)
        else:
            hh.set_month_amount(db, item_id, key, _cents_or_none(form.get("amount")),
                                also_future=bool(form.get("future")))
        db.commit()
        flash(request, "Το ποσό του μήνα ενημερώθηκε.")
    except hh.BudgetError as exc:
        db.rollback()
        flash(request, str(exc))
    return RedirectResponse(f"/budget/line/{item_id}/{key}", status_code=303)


@router.post("/budget/tx/{tx_id}/edit")
async def tx_edit(request: Request, tx_id: int, db: Session = Depends(get_db),
                  _u: User = Depends(current_user)):
    form = await request.form()
    try:
        hh.update_transaction(db, tx_id, form.get("amount", ""), _date(form.get("on_date")),
                              form.get("description"))
        db.commit()
        flash(request, "Η κίνηση διορθώθηκε.")
    except (hh.BudgetError, ValueError) as exc:
        db.rollback()
        flash(request, str(exc))
    return RedirectResponse(_back(form), status_code=303)


@router.get("/budget/extra/{kind}/{cat_id}/{key}", response_class=HTMLResponse)
def extra_page(request: Request, kind: str, cat_id: int, key: str,
               db: Session = Depends(get_db), _u: User = Depends(current_user)):
    from fastapi import HTTPException

    from app.modules.household.models import BudgetCategory

    if kind not in ("income", "expense"):
        raise HTTPException(404)
    cat = db.get(BudgetCategory, cat_id) if cat_id else None
    return render(request, "household/extra.html", {
        "kind": kind, "cat": cat, "key": key,
        "txs": hh.extra_transactions(db, kind, cat.id if cat else None, key),
        "today": hh._today().isoformat()})


@router.get("/budget/teach/{kind}/{ident}/{key}", response_class=HTMLResponse)
def teach_page(request: Request, kind: str, ident: int, key: str,
               db: Session = Depends(get_db), _u: User = Depends(current_user)):
    from fastapi import HTTPException

    row = next((r for r in hh.teaching_cash(db, key) if r.ref == f"{kind}:{ident}"), None)
    if kind == "s":
        payments = [p for p in fin.payments_in_month(db, key)
                    if p.student_id == ident and p.voided_at is None]
        ags = [a for a in fin.student_agreements(db) if a.student_id == ident]
        new_url = f"/payments/new?agreement={ags[0].id}" if ags else None
    elif kind == "o":
        payments = [p for p in fin.payments_in_month(db, key)
                    if p.organization_id == ident and p.voided_at is None]
        new_url = f"/payments/new?org={ident}&period={fin.add_months(key, -1)}"
    else:
        raise HTTPException(404)
    back = f"/budget/teach/{kind}/{ident}/{key}"
    return render(request, "household/teach.html", {
        "row": row, "kind": kind, "ident": ident, "key": key, "payments": payments,
        "new_url": f"{new_url}&back={back}" if new_url else None})


@router.get("/budget/sheet.xlsx")
def sheet_xlsx(m: str | None = None, db: Session = Depends(get_db),
               _u: User = Depends(current_user)):
    from urllib.parse import quote

    from app.modules.household import report

    key = m or fin.month_key(hh._today())
    fin.month_first(key)
    sh = hh.month_sheet(db, key)
    return Response(report.sheet_xlsx(sh), media_type=(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
        headers={"Content-Disposition":
                 f"attachment; filename*=UTF-8''{quote(report.file_name(sh))}"})


@router.post("/budget/claude")
async def claude_access(request: Request, db: Session = Depends(get_db),
                        _u: User = Depends(current_user)):
    form = await request.form()
    on = bool(form.get("on"))
    hh.sch.set_setting(db, hh.CLAUDE_KEY, "1" if on else "0")
    db.commit()
    flash(request, "Το Claude βλέπει πλέον τα προσωπικά οικονομικά." if on
          else "Το Claude δεν βλέπει πια τα προσωπικά οικονομικά.")
    return RedirectResponse("/budget/setup#claude", status_code=303)
