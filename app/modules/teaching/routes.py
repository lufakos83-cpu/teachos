"""Σελίδες: πιστοποιήσεις, τράπεζα ασκήσεων, ύλη τμημάτων."""

from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.models import User
from app.core.text import fold
from app.modules.directory import service as directory
from app.modules.directory.models import ClassGroup
from app.modules.directory.service import ValidationError
from app.modules.schedule import service as sch
from app.modules.schedule.models import Lesson
from app.modules.teaching import service as tch
from app.modules.teaching.models import DIFFICULTY
from app.web import current_user, flash, get_db, render

router = APIRouter()


def _date(value: str | None) -> date | None:
    value = (value or "").strip()
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValidationError("Μη έγκυρη ημερομηνία") from exc


def _int(value: str | None, default: int | None = None) -> int | None:
    value = (value or "").strip()
    if not value:
        return default
    try:
        return int(value)
    except ValueError as exc:
        raise ValidationError(f"Μη έγκυρος αριθμός: {value}") from exc


def _back(value: str | None, default: str) -> str:
    return value if value and value.startswith("/") and not value.startswith("//") else default


def _groups(db: Session) -> list[ClassGroup]:
    groups = list(db.scalars(select(ClassGroup).where(ClassGroup.archived_at.is_(None))))
    groups.sort(key=lambda g: (g.organization.name, g.name))
    return groups


def _target(value: str | None) -> tuple[int | None, int | None]:
    kind, _, ident = (value or "").partition(":")
    if kind == "s" and ident.isdigit():
        return int(ident), None
    if kind == "g" and ident.isdigit():
        return None, int(ident)
    return None, None


# =================== Πιστοποιήσεις ===================

@router.get("/certifications", response_class=HTMLResponse)
def certifications(request: Request, db: Session = Depends(get_db),
                   _u: User = Depends(current_user)):
    return render(request, "teaching/certifications.html", {"board": tch.cert_board(db)})


@router.post("/goals/{goal_id}/exam")
async def goal_exam(request: Request, goal_id: int, db: Session = Depends(get_db),
                    _u: User = Depends(current_user)):
    form = await request.form()
    goal = tch.get_goal(db, goal_id)
    try:
        tch.set_exam(db, goal_id, exam_date=_date(form.get("exam_date")),
                     pass_pct=_int(form.get("pass_pct"), 70) or 70, notes=form.get("notes"))
        db.commit()
        flash(request, f"Αποθηκεύτηκε η εξέταση {goal.title}.")
    except ValidationError as exc:
        db.rollback()
        flash(request, str(exc))
    return RedirectResponse(_back(form.get("back"), f"/students/{goal.student_id}#goals"),
                            status_code=303)


@router.post("/goals/{goal_id}/scores")
async def goal_score(request: Request, goal_id: int, db: Session = Depends(get_db),
                     _u: User = Depends(current_user)):
    form = await request.form()
    goal = tch.get_goal(db, goal_id)
    try:
        tch.add_score(db, goal_id, score_pct=_int(form.get("score_pct")) or 0,
                      source=form.get("source", ""), taken_on=_date(form.get("taken_on")),
                      notes=form.get("notes"))
        db.commit()
        flash(request, "Ο βαθμός καταχωρίστηκε.")
    except ValidationError as exc:
        db.rollback()
        flash(request, str(exc))
    return RedirectResponse(_back(form.get("back"), f"/students/{goal.student_id}#goals"),
                            status_code=303)


@router.post("/scores/{score_id}/void")
async def score_void(request: Request, score_id: int, db: Session = Depends(get_db),
                     _u: User = Depends(current_user)):
    try:
        ps = tch.void_score(db, score_id)
        db.commit()
    except ValidationError as exc:
        raise HTTPException(404, str(exc)) from exc
    return RedirectResponse(f"/students/{ps.goal.student_id}#goals", status_code=303)


# =================== Τράπεζα ασκήσεων ===================

@router.get("/exercises", response_class=HTMLResponse)
def exercises(request: Request, q: str = "", subject: str = "", topic: str = "",
              difficulty: str = "", fresh: str = "", db: Session = Depends(get_db),
              _u: User = Depends(current_user)):
    ctx = {"q": q, "subject": subject, "topic": topic, "difficulty": difficulty, "fresh": fresh,
           "subjects": directory.list_subjects(db), "levels": DIFFICULTY,
           "students": directory.find_students(db), "groups": _groups(db)}
    if not (subject or q or topic or difficulty or fresh):
        return render(request, "teaching/categories.html",
                      {**ctx, "categories": tch.categories(db)})
    sid, gid = _target(fresh)
    items = tch.search_exercises(db, q, subject=subject or None, topic=topic or None,
                                 difficulty=_int(difficulty), not_given_student_id=sid,
                                 not_given_group_id=gid)
    topics = sorted({e.topic for e in items if e.topic}, key=fold)
    return render(request, "teaching/exercises.html", {
        **ctx, "items": items, "grouped": tch.by_topic(items), "topics": topics,
        "category": "Χωρίς κατηγορία" if subject == "-" else subject})


@router.post("/exercises/categories")
async def category_new(request: Request, db: Session = Depends(get_db),
                       _u: User = Depends(current_user)):
    form = await request.form()
    name = (form.get("name") or "").strip()
    if name:
        directory.get_or_create_subject(db, name)
        db.commit()
        flash(request, f"Η κατηγορία «{name}» δημιουργήθηκε.")
    return RedirectResponse("/exercises", status_code=303)


@router.post("/exercises/bulk")
async def exercise_bulk(request: Request, db: Session = Depends(get_db),
                        _u: User = Depends(current_user)):
    form = await request.form()
    ids = [int(v) for v in form.getlist("ids") if str(v).isdigit()]
    back = _back(form.get("back"), "/exercises")
    action = form.get("action")
    try:
        if not ids:
            raise ValidationError("Δεν τσέκαρες καμία άσκηση")
        if action == "delete":
            n = tch.delete_exercises(db, ids)
            db.commit()
            flash(request, f"Διαγράφηκαν {n} ασκήσεις.")
        elif action == "move":
            n = tch.move_exercises(db, ids, form.get("move_subject"), form.get("move_topic"))
            db.commit()
            flash(request, f"Μετακινήθηκαν {n} ασκήσεις.")
        else:
            sid, gid = _target(form.get("target"))
            built = tch.build_test(db, request.app.state.settings, ids,
                                   title=form.get("title", "").strip() or "Διαγώνισμα",
                                   student_id=sid, class_group_id=gid, intro=form.get("intro"),
                                   with_solutions=bool(form.get("solutions")),
                                   single_file=form.get("layout") != "separate")
            db.commit()
            flash(request, f"Το διαγώνισμα δημιουργήθηκε με {len(ids)} ασκήσεις.")
            return RedirectResponse(f"/materials/{built.test_material_id}", status_code=303)
    except ValidationError as exc:
        db.rollback()
        flash(request, str(exc))
    return RedirectResponse(back, status_code=303)


@router.post("/exercises/new")
async def exercise_new(request: Request, db: Session = Depends(get_db),
                       _u: User = Depends(current_user)):
    form = await request.form()
    try:
        ex = tch.add_exercise(db, title=form.get("title", ""), body=form.get("body", ""),
                              solution=form.get("solution"), subject=form.get("subject"),
                              topic=form.get("topic"), difficulty=_int(form.get("difficulty"), 2),
                              tags=form.get("tags"))
        db.commit()
        flash(request, f"Η άσκηση «{ex.title}» μπήκε στην τράπεζα.")
    except ValidationError as exc:
        db.rollback()
        flash(request, str(exc))
    from urllib.parse import quote

    return RedirectResponse(f"/exercises?subject={quote(form.get('subject') or '-')}",
                            status_code=303)


@router.get("/exercises/{exercise_id}", response_class=HTMLResponse)
def exercise_detail(request: Request, exercise_id: int, db: Session = Depends(get_db),
                    _u: User = Depends(current_user)):
    try:
        ex = tch.get_exercise(db, exercise_id)
    except ValidationError as exc:
        raise HTTPException(404, str(exc)) from exc
    return render(request, "teaching/exercise.html", {
        "ex": ex, "levels": DIFFICULTY, "subjects": directory.list_subjects(db),
        "topics": tch.topics(db)})


@router.post("/exercises/{exercise_id}/edit")
async def exercise_edit(request: Request, exercise_id: int, db: Session = Depends(get_db),
                        _u: User = Depends(current_user)):
    form = await request.form()
    try:
        tch.update_exercise(db, exercise_id, title=form.get("title", ""),
                            body=form.get("body", ""), solution=form.get("solution"),
                            subject=form.get("subject"), topic=form.get("topic"),
                            difficulty=_int(form.get("difficulty"), 2), tags=form.get("tags"))
        db.commit()
        flash(request, "Αποθηκεύτηκε.")
    except ValidationError as exc:
        db.rollback()
        flash(request, str(exc))
    return RedirectResponse(f"/exercises/{exercise_id}", status_code=303)


@router.post("/exercises/{exercise_id}/delete")
def exercise_delete(request: Request, exercise_id: int, db: Session = Depends(get_db),
                    _u: User = Depends(current_user)):
    ex = tch.get_exercise(db, exercise_id)
    subject = ex.subject.name if ex.subject else "-"
    tch.delete_exercises(db, [exercise_id])
    db.commit()
    flash(request, "Η άσκηση διαγράφηκε.")
    from urllib.parse import quote

    return RedirectResponse(f"/exercises?subject={quote(subject)}", status_code=303)


@router.post("/exercises/{exercise_id}/archive")
def exercise_archive(request: Request, exercise_id: int, db: Session = Depends(get_db),
                     _u: User = Depends(current_user)):
    ex = tch.get_exercise(db, exercise_id)
    tch.archive_exercise(db, exercise_id, archive=ex.archived_at is None)
    db.commit()
    return RedirectResponse(f"/exercises/{exercise_id}", status_code=303)


# =================== Ύλη ===================

@router.get("/syllabus", response_class=HTMLResponse)
def syllabus_overview(request: Request, db: Session = Depends(get_db),
                      _u: User = Depends(current_user)):
    rows = [(g, p) for g, p in tch.groups_with_syllabus(db)]
    rows.sort(key=lambda r: (r[0].organization.name, r[0].name))
    return render(request, "teaching/syllabus_overview.html", {"rows": rows})


@router.get("/groups/{group_id}/syllabus", response_class=HTMLResponse)
def group_syllabus(request: Request, group_id: int, db: Session = Depends(get_db),
                   _u: User = Depends(current_user)):
    g = db.get(ClassGroup, group_id)
    if g is None:
        raise HTTPException(404, "Το τμήμα δεν βρέθηκε")
    lessons = list(db.scalars(select(Lesson).where(
        Lesson.class_group_id == g.id, Lesson.status != "cancelled",
        Lesson.start_at <= sch.utc_now()).order_by(Lesson.start_at.desc()).limit(20)))
    return render(request, "teaching/syllabus.html", {
        "g": g, "p": tch.syllabus_progress(db, g.id), "lessons": lessons, "local": sch.local})


@router.post("/groups/{group_id}/syllabus/add")
async def syllabus_add(request: Request, group_id: int, db: Session = Depends(get_db),
                       _u: User = Depends(current_user)):
    form = await request.form()
    try:
        items = tch.add_syllabus(db, group_id, form.get("text", ""))
        db.commit()
        flash(request, f"Προστέθηκαν {len(items)} ενότητες.")
    except ValidationError as exc:
        db.rollback()
        flash(request, str(exc))
    return RedirectResponse(f"/groups/{group_id}/syllabus", status_code=303)


@router.post("/syllabus/{item_id}/{action}")
async def syllabus_action(request: Request, item_id: int, action: str,
                          db: Session = Depends(get_db), _u: User = Depends(current_user)):
    form = await request.form()
    gid = None
    try:
        item = tch.get_item(db, item_id)
        gid = item.class_group_id
        if action == "done":
            tch.mark_done(db, [item_id], lesson_id=_int(form.get("lesson_id")),
                          done_on=_date(form.get("done_on")))
        elif action == "undo":
            tch.undo_done(db, item_id)
        elif action == "up":
            tch.move_item(db, item_id, -1)
        elif action == "down":
            tch.move_item(db, item_id, 1)
        elif action == "edit":
            tch.update_item(db, item_id, topic=form.get("topic", ""),
                            week=_int(form.get("week")), planned_on=_date(form.get("planned_on")),
                            notes=form.get("notes"))
        elif action == "archive":
            tch.archive_item(db, item_id)
        else:
            raise HTTPException(404)
        db.commit()
    except ValidationError as exc:
        db.rollback()
        flash(request, str(exc))
        return RedirectResponse(f"/groups/{gid}/syllabus" if gid else "/syllabus",
                                status_code=303)
    return RedirectResponse(_back(form.get("back"), f"/groups/{gid}/syllabus#i{item_id}"),
                            status_code=303)
