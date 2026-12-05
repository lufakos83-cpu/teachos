"""Σελίδες: μαθητές, καρτέλα μαθητή, στόχοι, τιμές, οργανισμοί και τμήματα."""

from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.core.models import User
from app.core.money import MoneyError, parse_eur
from app.modules.agreements import service as ag_service
from app.modules.agreements.models import PAY_MODELS, Agreement
from app.modules.directory import service
from app.modules.directory.models import GOAL_STATUS_LABELS, Student, StudentGoal
from app.web import current_user, flash, get_db, render

router = APIRouter()


def _parse_date(text: str | None, default: date | None = None) -> date | None:
    if not text:
        return default
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise service.ValidationError(f"Μη έγκυρη ημερομηνία: {text}") from exc


def _int(text: str | None, default: int | None = None) -> int | None:
    if text is None or str(text).strip() == "":
        return default
    try:
        return int(str(text).replace(",", ".").split(".")[0])
    except ValueError as exc:
        raise service.ValidationError(f"Μη έγκυρος αριθμός: {text}") from exc


def _hours_to_minutes(text: str | None) -> int | None:
    if not text or not str(text).strip():
        return None
    try:
        return round(float(str(text).replace(",", ".")) * 60)
    except ValueError as exc:
        raise service.ValidationError(f"Μη έγκυρες ώρες: {text}") from exc


def _student_or_404(db: Session, student_id: int) -> Student:
    st = db.get(Student, student_id)
    if st is None:
        raise HTTPException(404, "Ο μαθητής δεν βρέθηκε")
    return st


def _student_input(form) -> service.StudentInput:  # noqa: ANN001
    return service.StudentInput(
        first_name=form.get("first_name", ""), last_name=form.get("last_name", ""),
        is_minor=form.get("is_minor") == "on", level=form.get("level"),
        email=form.get("email"), phone=form.get("phone"),
        calendar_title=form.get("calendar_title"), notes=form.get("notes"),
        guardian_name=form.get("guardian_name"), guardian_relation=form.get("guardian_relation"),
        guardian_phone=form.get("guardian_phone"), guardian_email=form.get("guardian_email"),
    )


# ---------- Μαθητές ----------

@router.get("/students", response_class=HTMLResponse)
def students(request: Request, q: str = "", archived: int = 0,
             db: Session = Depends(get_db), _u: User = Depends(current_user)):
    rows = []
    for st in service.find_students(db, q, include_archived=bool(archived)):
        ags = ag_service.agreements_for_student(db, st.id)
        rows.append({"student": st, "agreement": ags[0] if ags else None,
                     "summary": ag_service.summarize(ags[0]) if ags else None})
    return render(request, "students/list.html", {"rows": rows, "q": q, "archived": archived})


@router.get("/students/new", response_class=HTMLResponse)
def student_new(request: Request, _u: User = Depends(current_user)):
    return render(request, "students/form.html", {
        "student": None, "form": {"unit_minutes": "60", "pay_model": "prepaid_cycle",
                                  "rate": "25", "valid_from": date.today().isoformat()},
        "pay_models": PAY_MODELS, "error": None,
    })


@router.post("/students/new", response_class=HTMLResponse)
async def student_create(request: Request, db: Session = Depends(get_db),
                         _u: User = Depends(current_user)):
    form = dict(await request.form())
    try:
        rate_cents = parse_eur(form.get("rate", ""))
        st = service.save_student(db, _student_input(form))
        activity = next((a for a in service.list_activities(db) if a.kind == "individual"), None)
        if activity is None:
            activity = service.get_or_create_activity(db, "Online ιδιαίτερα",
                                                      "individual")
        ag_service.create_agreement(db, ag_service.AgreementInput(
            activity_id=activity.id, student_id=st.id, subject=form.get("subject"),
            pay_model=form.get("pay_model", "prepaid_cycle"), rate_cents=rate_cents,
            unit_minutes=_int(form.get("unit_minutes"), 60),
            valid_from=_parse_date(form.get("valid_from"), date.today()),
            cycle_minutes=_hours_to_minutes(form.get("cycle_hours")),
            discount_pct=_int(form.get("discount_pct"), 0) or 0,
        ))
        if form.get("goal"):
            service.add_goal(db, st.id, form["goal"], form.get("goal_status", "preparing"))
        db.commit()
    except (service.ValidationError, MoneyError) as exc:
        db.rollback()
        return render(request, "students/form.html", {
            "student": None, "form": form, "pay_models": PAY_MODELS, "error": str(exc),
        }, status_code=422)
    flash(request, f"Ο μαθητής «{st.full_name}» καταχωρίστηκε.")
    return RedirectResponse(f"/students/{st.id}", status_code=303)


@router.get("/students/{student_id}", response_class=HTMLResponse)
def student_card(request: Request, student_id: int, db: Session = Depends(get_db),
                 _u: User = Depends(current_user)):
    st = _student_or_404(db, student_id)
    ags = ag_service.agreements_for_student(db, st.id, include_archived=True)
    from app.modules.finance import service as fin
    from app.modules.materials import service as mat
    from app.modules.materials.models import MATERIAL_KINDS
    from app.modules.schedule import service as sch
    from app.modules.teaching import service as tch

    balances = [fin.student_balance(db, a) for a in ags if a.archived_at is None]
    lessons = sch.lessons_for_student(db, st.id)
    now = sch.utc_now()
    return render(request, "students/card.html", {
        "balances": balances,
        "material_links": mat.links_for(db, student_id=st.id), "material_kinds": MATERIAL_KINDS,
        "upcoming": [x for x in lessons if x.start_at >= now][:5],
        "recent": [x for x in reversed(lessons) if x.start_at < now][:10],
        "lesson_value": sch.lesson_value_cents, "local": sch.local,
        "student": st,
        "agreements": [(a, ag_service.summarize(a)) for a in ags],
        "goal_labels": GOAL_STATUS_LABELS, "today": date.today().isoformat(),
        "readiness": {g.id: tch.readiness(db, g) for g in st.goals},
    })


@router.get("/students/{student_id}/edit", response_class=HTMLResponse)
def student_edit(request: Request, student_id: int, db: Session = Depends(get_db),
                 _u: User = Depends(current_user)):
    st = _student_or_404(db, student_id)
    g = st.guardians[0] if st.guardians else None
    form = {
        "first_name": st.first_name, "last_name": st.last_name,
        "is_minor": "on" if st.is_minor else "", "level": st.level or "",
        "email": st.email or "", "phone": st.phone or "",
        "calendar_title": st.calendar_title or "", "notes": st.notes or "",
        "guardian_name": g.full_name if g else "", "guardian_relation": g.relation if g else "",
        "guardian_phone": g.phone if g else "", "guardian_email": g.email if g else "",
    }
    return render(request, "students/form.html",
                  {"student": st, "form": form, "pay_models": PAY_MODELS, "error": None})


@router.post("/students/{student_id}/edit", response_class=HTMLResponse)
async def student_update(request: Request, student_id: int, db: Session = Depends(get_db),
                         _u: User = Depends(current_user)):
    st = _student_or_404(db, student_id)
    form = dict(await request.form())
    try:
        service.save_student(db, _student_input(form), student_id=st.id)
        db.commit()
    except service.ValidationError as exc:
        db.rollback()
        return render(request, "students/form.html", {
            "student": st, "form": form, "pay_models": PAY_MODELS, "error": str(exc),
        }, status_code=422)
    flash(request, "Οι αλλαγές αποθηκεύτηκαν.")
    return RedirectResponse(f"/students/{st.id}", status_code=303)


@router.post("/students/{student_id}/archive")
def student_archive(request: Request, student_id: int, db: Session = Depends(get_db),
                    _u: User = Depends(current_user)):
    st = _student_or_404(db, student_id)
    restore = st.archived_at is not None
    service.archive_student(db, st.id, archive=not restore)
    db.commit()
    flash(request, "Ο μαθητής επανήλθε." if restore else
          "Ο μαθητής αρχειοθετήθηκε. Όλο το ιστορικό του διατηρείται.")
    return RedirectResponse(f"/students/{st.id}", status_code=303)


# ---------- Στόχοι ----------

@router.post("/students/{student_id}/goals")
async def goal_add(request: Request, student_id: int, db: Session = Depends(get_db),
                   _u: User = Depends(current_user)):
    _student_or_404(db, student_id)
    form = await request.form()
    try:
        service.add_goal(db, student_id, form.get("title", ""), form.get("status", "preparing"),
                         _parse_date(form.get("achieved_on")))
        db.commit()
        flash(request, "Ο στόχος προστέθηκε.")
    except service.ValidationError as exc:
        db.rollback()
        flash(request, str(exc))
    return RedirectResponse(f"/students/{student_id}", status_code=303)


@router.post("/goals/{goal_id}/status")
async def goal_status(request: Request, goal_id: int, db: Session = Depends(get_db),
                      _u: User = Depends(current_user)):
    goal = db.get(StudentGoal, goal_id)
    if goal is None:
        raise HTTPException(404, "Ο στόχος δεν βρέθηκε")
    form = await request.form()
    try:
        achieved = _parse_date(form.get("achieved_on"),
                               date.today() if form.get("status") == "passed" else None)
        service.update_goal_status(db, goal_id, form.get("status", ""), achieved)
        db.commit()
        flash(request, "Ο στόχος ενημερώθηκε.")
    except service.ValidationError as exc:
        db.rollback()
        flash(request, str(exc))
    return RedirectResponse(f"/students/{goal.student_id}", status_code=303)


# ---------- Τιμές ----------

@router.post("/agreements/{agreement_id}/rate")
async def agreement_rate(request: Request, agreement_id: int, db: Session = Depends(get_db),
                         _u: User = Depends(current_user)):
    ag = db.get(Agreement, agreement_id)
    if ag is None:
        raise HTTPException(404, "Η συμφωνία δεν βρέθηκε")
    form = await request.form()
    back = f"/students/{ag.student_id}" if ag.student_id else "/orgs"
    try:
        ag_service.change_rate(db, ag.id, parse_eur(form.get("rate", "")),
                               _parse_date(form.get("valid_from"), date.today()),
                               form.get("reason") or None)
        db.commit()
        flash(request, "Η νέα τιμή καταχωρίστηκε. Οι παλαιότερες τιμές διατηρούνται.")
    except (service.ValidationError, MoneyError) as exc:
        db.rollback()
        flash(request, str(exc))
    return RedirectResponse(back, status_code=303)


# ---------- Οργανισμοί και τμήματα ----------

@router.get("/orgs", response_class=HTMLResponse)
def orgs(request: Request, db: Session = Depends(get_db), _u: User = Depends(current_user)):
    data = []
    for org in service.list_organizations(db):
        groups = []
        for g in org.class_groups:
            if g.archived_at:
                continue
            ags = ag_service.agreements_for_group(db, g.id)
            groups.append({"group": g, "agreement": ags[0] if ags else None,
                           "summary": ag_service.summarize(ags[0]) if ags else None})
        data.append({"org": org, "groups": groups})
    return render(request, "orgs/list.html", {"orgs": data,
                                              "today": date.today().isoformat()})


@router.post("/orgs/{org_id}/groups")
async def group_add(request: Request, org_id: int, db: Session = Depends(get_db),
                    _u: User = Depends(current_user)):
    form = await request.form()
    org = next((o for o in service.list_organizations(db) if o.id == org_id), None)
    if org is None:
        raise HTTPException(404, "Ο οργανισμός δεν βρέθηκε")
    try:
        group = service.save_class_group(
            db, organization_id=org.id, name=form.get("name", ""), subject=form.get("subject"),
            calendar_title=form.get("calendar_title"),
            units_per_meeting=_int(form.get("units_per_meeting"), 2) or 2,
        )
        template = next((ag for g in org.class_groups if g.id != group.id
                         for ag in ag_service.agreements_for_group(db, g.id)), None)
        rate_text = form.get("rate")
        if rate_text or template is None:
            rate = parse_eur(rate_text or "")
        else:
            rate = ag_service.current_rate(template)
        ag_service.create_agreement(db, ag_service.AgreementInput(
            activity_id=org.activity_id, class_group_id=group.id, subject=form.get("subject"),
            pay_model=template.pay_model if template else "monthly_arrears",
            rate_cents=rate, unit_minutes=template.unit_minutes if template else 45,
            valid_from=date.today(),
            delivery_mode=template.delivery_mode if template else "in_person",
            amount_basis=template.amount_basis if template else "net",
            pay_day_from=template.pay_day_from if template else 8,
            pay_day_to=template.pay_day_to if template else 10,
        ))
        db.commit()
        flash(request, f"Το τμήμα «{group.name}» προστέθηκε.")
    except (service.ValidationError, MoneyError) as exc:
        db.rollback()
        flash(request, str(exc))
    return RedirectResponse("/orgs", status_code=303)


@router.post("/groups/{group_id}/edit")
async def group_edit(request: Request, group_id: int, db: Session = Depends(get_db),
                     _u: User = Depends(current_user)):
    group = ag_service.group_by_id(db, group_id)
    if group is None:
        raise HTTPException(404, "Το τμήμα δεν βρέθηκε")
    form = await request.form()
    try:
        service.save_class_group(
            db, organization_id=group.organization_id, name=form.get("name", group.name),
            subject=form.get("subject"), calendar_title=form.get("calendar_title"),
            units_per_meeting=_int(form.get("units_per_meeting"), group.units_per_meeting),
            notes=group.notes, group_id=group.id,
        )
        db.commit()
        flash(request, "Το τμήμα ενημερώθηκε.")
    except service.ValidationError as exc:
        db.rollback()
        flash(request, str(exc))
    return RedirectResponse("/orgs", status_code=303)
