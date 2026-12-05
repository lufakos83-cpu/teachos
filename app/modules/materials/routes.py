"""Σελίδες υλικού: βιβλιοθήκη, ανέβασμα, ανάθεση, πακέτο για Claude."""

from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.models import User
from app.modules.directory import service as directory
from app.modules.directory.models import ClassGroup, Student
from app.modules.directory.service import ValidationError
from app.modules.materials import service as mat
from app.modules.materials.models import MATERIAL_KINDS, Material
from app.modules.schedule import service as sch
from app.modules.schedule.models import Lesson
from app.web import current_user, flash, get_db, render

router = APIRouter()


def _back(value: str | None, default: str) -> str:
    return value if value and value.startswith("/") and not value.startswith("//") else default


def _parse_target(value: str | None) -> tuple[int | None, int | None]:
    kind, _, ident = (value or "").partition(":")
    if kind == "s" and ident.isdigit():
        return int(ident), None
    if kind == "g" and ident.isdigit():
        return None, int(ident)
    return None, None


def _targets(db: Session) -> dict:
    groups = list(db.scalars(select(ClassGroup).where(ClassGroup.archived_at.is_(None))))
    groups.sort(key=lambda g: (g.organization.name, g.name))
    return {"students": directory.find_students(db), "groups": groups}


def _material_or_404(db: Session, material_id: int) -> Material:
    m = db.get(Material, material_id)
    if m is None:
        raise HTTPException(404, "Το υλικό δεν βρέθηκε")
    return m


@router.get("/materials", response_class=HTMLResponse)
def library(request: Request, q: str = "", kind: str = "", archived: int = 0,
            db: Session = Depends(get_db), _u: User = Depends(current_user)):
    items = mat.search_materials(db, q, kind or None, include_archived=bool(archived))
    return render(request, "materials/library.html", {
        "items": items, "q": q, "kind": kind, "archived": archived, "kinds": MATERIAL_KINDS,
        "targets": _targets(db), "subjects": directory.list_subjects(db)})


@router.post("/materials/upload")
async def upload(request: Request, files: list[UploadFile] = File(...),
                 kind: str = Form("other"), subject: str = Form(""), tags: str = Form(""),
                 target: str = Form(""), lesson_id: str = Form(""), back: str = Form(""),
                 db: Session = Depends(get_db), _u: User = Depends(current_user)):
    settings = request.app.state.settings
    back = _back(back, "/materials")
    sid, gid = _parse_target(target)
    added, dupes, errors = 0, 0, []
    for f in files:
        if not f.filename:
            continue
        data = await f.read()
        try:
            res = mat.add_material(db, settings, data=data, file_name=f.filename, kind=kind,
                                   subject=subject or None, tags=tags or None)
            if lesson_id.isdigit():
                mat.link_material(db, res.material.id, lesson_id=int(lesson_id))
            elif sid or gid:
                mat.link_material(db, res.material.id, student_id=sid, class_group_id=gid)
            db.commit()
            added += 0 if res.duplicate else 1
            dupes += 1 if res.duplicate else 0
        except ValidationError as exc:
            db.rollback()
            errors.append(f"{f.filename}: {exc}")
    parts = []
    if added:
        parts.append(f"Ανέβηκαν {added} αρχεία.")
    if dupes:
        parts.append(f"{dupes} υπήρχαν ήδη στη βιβλιοθήκη και συνδέθηκαν χωρίς να "
                     "ξαναποθηκευτούν.")
    parts.extend(errors)
    flash(request, " ".join(parts) or "Δεν επιλέχθηκε αρχείο.")
    return RedirectResponse(back, status_code=303)


@router.get("/materials/{material_id}", response_class=HTMLResponse)
def detail(request: Request, material_id: int, db: Session = Depends(get_db),
           _u: User = Depends(current_user)):
    m = _material_or_404(db, material_id)
    return render(request, "materials/detail.html", {
        "m": m, "kinds": MATERIAL_KINDS, "targets": _targets(db),
        "today": date.today().isoformat(),
        "inline": m.extension in mat.INLINE_TYPES})


@router.get("/materials/{material_id}/file")
def file(request: Request, material_id: int, download: int = 0, db: Session = Depends(get_db),
         _u: User = Depends(current_user)):
    m = _material_or_404(db, material_id)
    path = mat.material_path(request.app.state.settings, m)
    if not path.exists():
        raise HTTPException(404, "Το αρχείο λείπει από τον δίσκο. Επανάφερέ το από το Drive.")
    inline = not download and m.extension in mat.INLINE_TYPES
    media = mat.INLINE_TYPES.get(m.extension) if inline else "application/octet-stream"
    return FileResponse(path, media_type=media, filename=m.file_name,
                        content_disposition_type="inline" if inline else "attachment",
                        headers={"X-Content-Type-Options": "nosniff",
                                 "Content-Security-Policy": "sandbox"})


@router.post("/materials/{material_id}/edit")
async def edit(request: Request, material_id: int, db: Session = Depends(get_db),
               _u: User = Depends(current_user)):
    form = await request.form()
    try:
        mat.update_material(db, material_id, title=form.get("title", ""),
                            kind=form.get("kind", "other"), subject=form.get("subject"),
                            tags=form.get("tags"), notes=form.get("notes"))
        db.commit()
        flash(request, "Αποθηκεύτηκε.")
    except ValidationError as exc:
        db.rollback()
        flash(request, str(exc))
    return RedirectResponse(f"/materials/{material_id}", status_code=303)


@router.post("/materials/attach")
async def attach(request: Request, db: Session = Depends(get_db),
                 _u: User = Depends(current_user)):
    form = await request.form()
    mid, lid = str(form.get("mid", "")), str(form.get("lesson_id", ""))
    back = _back(form.get("back"), "/materials")
    if not (mid.isdigit() and lid.isdigit()):
        flash(request, "Διάλεξε υλικό")
        return RedirectResponse(back, status_code=303)
    try:
        mat.link_material(db, int(mid), lesson_id=int(lid))
        db.commit()
        flash(request, "Το υλικό συνδέθηκε με το μάθημα.")
    except ValidationError as exc:
        db.rollback()
        flash(request, str(exc))
    return RedirectResponse(back, status_code=303)


@router.post("/materials/{material_id}/link")
async def link(request: Request, material_id: int, db: Session = Depends(get_db),
               _u: User = Depends(current_user)):
    form = await request.form()
    back = _back(form.get("back"), f"/materials/{material_id}")
    try:
        lesson_id = form.get("lesson_id")
        if lesson_id and str(lesson_id).isdigit():
            mat.link_material(db, material_id, lesson_id=int(lesson_id))
        else:
            sid, gid = _parse_target(form.get("target"))
            given = form.get("given_on")
            mat.link_material(db, material_id, student_id=sid, class_group_id=gid,
                              given_on=date.fromisoformat(given) if given else None,
                              note=form.get("note"))
        db.commit()
        flash(request, "Το υλικό συνδέθηκε.")
    except (ValidationError, ValueError) as exc:
        db.rollback()
        flash(request, str(exc))
    return RedirectResponse(back, status_code=303)


@router.post("/materials/links/{link_id}/delete")
async def unlink(request: Request, link_id: int, db: Session = Depends(get_db),
                 _u: User = Depends(current_user)):
    form = await request.form()
    try:
        mid = mat.unlink(db, link_id)
        db.commit()
        flash(request, "Η σύνδεση αφαιρέθηκε. Το αρχείο μένει στη βιβλιοθήκη.")
        back = _back(form.get("back"), f"/materials/{mid}")
    except ValidationError as exc:
        db.rollback()
        flash(request, str(exc))
        back = _back(form.get("back"), "/materials")
    return RedirectResponse(back, status_code=303)


@router.post("/materials/{material_id}/archive")
def archive(request: Request, material_id: int, db: Session = Depends(get_db),
            _u: User = Depends(current_user)):
    m = _material_or_404(db, material_id)
    restore = m.archived_at is not None
    mat.archive_material(db, m.id, archive=not restore)
    db.commit()
    flash(request, "Επανήλθε στη βιβλιοθήκη." if restore else
          "Αρχειοθετήθηκε. Το αρχείο δεν σβήστηκε και επανέρχεται όποτε θέλεις.")
    return RedirectResponse(f"/materials/{m.id}", status_code=303)


# ---------- Υλικό τμήματος ----------

@router.get("/groups/{group_id}/materials", response_class=HTMLResponse)
def group_materials(request: Request, group_id: int, db: Session = Depends(get_db),
                    _u: User = Depends(current_user)):
    g = db.get(ClassGroup, group_id)
    if g is None:
        raise HTTPException(404, "Το τμήμα δεν βρέθηκε")
    recent = list(db.scalars(select(Lesson).where(Lesson.class_group_id == g.id,
                                                  Lesson.status == "done")
                             .order_by(Lesson.start_at.desc()).limit(8)))
    return render(request, "materials/group.html", {
        "g": g, "links": mat.links_for(db, class_group_id=g.id), "kinds": MATERIAL_KINDS,
        "recent": recent, "local": sch.local})


# ---------- Πακέτο για Claude ----------

@router.get("/claude-pack", response_class=HTMLResponse)
def claude_pack(request: Request, student: int | None = None, group: int | None = None,
                request_kind: str = "exercises", topic: str = "", use_name: int = 0,
                lessons: int = 6, db: Session = Depends(get_db), _u: User = Depends(current_user)):
    if student is None and group is None:
        raise HTTPException(400, "Λείπει μαθητής ή τμήμα")
    target = db.get(Student, student) if student else db.get(ClassGroup, group)
    if target is None:
        raise HTTPException(404, "Δεν βρέθηκε")
    try:
        text = mat.claude_pack(db, student_id=student, class_group_id=group,
                               request=request_kind, topic=topic, use_name=bool(use_name),
                               lessons=max(1, min(lessons, 20)))
    except ValidationError as exc:
        raise HTTPException(400, str(exc)) from exc
    name = target.full_name if student else f"{target.organization.name} · {target.name}"
    return render(request, "materials/claude_pack.html", {
        "text": text, "student": student, "group": group, "name": name,
        "request_kind": request_kind, "topic": topic, "use_name": use_name, "lessons": lessons,
        "requests": mat.PACK_REQUESTS,
        "back": f"/students/{student}" if student else f"/groups/{group}/materials"})


# ---------- Λήψη σε άλλον υπολογιστή ----------

@router.post("/materials/share", response_class=HTMLResponse)
async def share(request: Request, db: Session = Depends(get_db),
                _u: User = Depends(current_user)):
    import segno

    from app.integrations.connector import links
    from app.integrations.connector.manage import PUBLIC_URL_KEY

    form = await request.form()
    ids = [int(v) for v in form.getlist("ids") if str(v).isdigit()]
    lesson_id = form.get("lesson_id")
    if lesson_id and str(lesson_id).isdigit():
        ids += [ln.material_id for ln in mat.links_for_lesson(db, int(lesson_id))]
    public_url = sch.get_setting(db, PUBLIC_URL_KEY)
    if not public_url:
        flash(request, "Χρειάζεται πρώτα το connector-setup (δημόσια διεύθυνση).")
        return RedirectResponse(_back(form.get("back"), "/materials"), status_code=303)
    names = [m.file_name for m in (db.get(Material, i) for i in ids)
             if m is not None and m.archived_at is None]
    if not names:
        flash(request, "Δεν υπάρχουν αρχεία για λήψη.")
        return RedirectResponse(_back(form.get("back"), "/materials"), status_code=303)
    link = links.create(request.app.state.settings.data_dir, ids,
                        float(form.get("hours") or links.DEFAULT_HOURS))
    from datetime import datetime

    url = link.url(public_url)
    return render(request, "materials/share.html", {
        "url": url, "code": link.pretty, "names": names,
        "base": public_url.removeprefix("https://") + "/d",
        "expires": datetime.fromtimestamp(link.expires_at).strftime("%H:%M"),
        "qr": segno.make(url, error="m").svg_inline(scale=5, dark="#1f2a27"),
        "back": _back(form.get("back"), "/materials")})
