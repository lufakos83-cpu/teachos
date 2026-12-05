"""Σελίδες εισαγωγής: ανέβασμα, προεπισκόπηση, οριστικοποίηση, αναίρεση."""

from __future__ import annotations

import secrets
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from app.core.models import User
from app.modules.directory.service import ValidationError
from app.modules.imports import service
from app.web import current_user, flash, get_db, render

router = APIRouter()
ALLOWED = {".csv", ".xlsx", ".xlsm", ".txt"}
MAX_BYTES = 5 * 1024 * 1024


def _staging_dir(request: Request) -> Path:
    d = request.app.state.settings.data_dir / "imports"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _staged_file(request: Request, token: str) -> Path:
    if not token.isalnum():
        raise HTTPException(400, "Μη έγκυρο αναγνωριστικό εισαγωγής")
    matches = list(_staging_dir(request).glob(f"{token}.*"))
    if not matches:
        raise HTTPException(404, "Το αρχείο της προεπισκόπησης δεν βρέθηκε. Ανέβασέ το ξανά.")
    return matches[0]


@router.get("/imports", response_class=HTMLResponse)
def imports_page(request: Request, db: Session = Depends(get_db),
                 _u: User = Depends(current_user)):
    return render(request, "imports/index.html", {"batches": service.list_batches(db)})


@router.get("/imports/template.csv")
def template(_u: User = Depends(current_user)):
    return Response(service.template_csv(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": "attachment; filename=protypo_mathites.csv"})


@router.post("/imports/preview", response_class=HTMLResponse)
async def preview(request: Request, file: UploadFile = File(...),
                  db: Session = Depends(get_db), _u: User = Depends(current_user)):
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in ALLOWED:
        flash(request, "Υποστηρίζονται αρχεία CSV και Excel (.xlsx).")
        return RedirectResponse("/imports", status_code=303)
    data = await file.read()
    if len(data) > MAX_BYTES:
        flash(request, "Το αρχείο είναι πολύ μεγάλο (όριο 5 MB).")
        return RedirectResponse("/imports", status_code=303)
    token = secrets.token_hex(12)
    staged = _staging_dir(request) / f"{token}{suffix}"
    staged.write_bytes(data)
    try:
        table = service.read_table(staged)
    except Exception:  # noqa: BLE001  (κατεστραμμένο ή άγνωστο αρχείο)
        staged.unlink(missing_ok=True)
        flash(request, "Το αρχείο δεν διαβάστηκε. Έλεγξε ότι είναι CSV ή Excel.")
        return RedirectResponse("/imports", status_code=303)
    result = service.validate_rows(db, table, file.filename or staged.name)
    return render(request, "imports/preview.html", {"preview": result, "token": token})


@router.post("/imports/commit")
def commit(request: Request, token: str = Form(...), file_name: str = Form(...),
           db: Session = Depends(get_db), _u: User = Depends(current_user)):
    staged = _staged_file(request, token)
    result = service.validate_rows(db, service.read_table(staged), file_name)
    try:
        batch = service.commit_preview(db, result)
        db.commit()
    except ValidationError as exc:
        db.rollback()
        flash(request, str(exc))
        return RedirectResponse("/imports", status_code=303)
    staged.unlink(missing_ok=True)
    flash(request, f"Εισήχθησαν {batch.rows_created} μαθητές. Μπορείς να αναιρέσεις την "
                   "εισαγωγή από αυτή τη σελίδα.")
    return RedirectResponse("/imports", status_code=303)


@router.post("/imports/cancel")
def cancel(request: Request, token: str = Form(...), _u: User = Depends(current_user)):
    _staged_file(request, token).unlink(missing_ok=True)
    flash(request, "Η εισαγωγή ακυρώθηκε. Δεν άλλαξε τίποτα.")
    return RedirectResponse("/imports", status_code=303)


@router.post("/imports/{batch_id}/rollback")
def rollback(request: Request, batch_id: int, db: Session = Depends(get_db),
             _u: User = Depends(current_user)):
    try:
        removed = service.rollback_batch(db, batch_id)
        db.commit()
        flash(request, f"Η εισαγωγή αναιρέθηκε ({removed} μαθητές αφαιρέθηκαν).")
    except ValidationError as exc:
        db.rollback()
        flash(request, str(exc))
    return RedirectResponse("/imports", status_code=303)
