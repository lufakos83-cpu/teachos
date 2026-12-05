"""Βήμα 1: σελίδες, CLI και έλεγχος migration."""

from __future__ import annotations

import json
import re

from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext

from app import cli
from app.db import Base, make_engine
from tests.conftest import PASSWORD

CSV = "Όνομα;Τιμή;Τρόπος πληρωμής;Κύκλος ωρών\nΆρης;25;προπληρωμή;8\nΧ;;;\n"


def test_pages_require_login(client):
    for path in ("/students", "/orgs", "/imports"):
        r = client.get(path, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login"


def test_student_create_and_card(logged_in):
    r = logged_in.post("/students/new", data={
        "first_name": "Δανάη", "is_minor": "on", "subject": "ΑΕΠΠ",
        "pay_model": "prepaid_cycle", "rate": "25", "unit_minutes": "60",
        "cycle_hours": "12", "discount_pct": "10", "valid_from": "2026-09-01",
        "goal": "Πανελλαδικές"}, follow_redirects=False)
    assert r.status_code == 303
    card = logged_in.get(r.headers["location"]).text
    assert "Δανάη" in card and "270,00 €" in card and "ανήλικος" in card
    assert "Πανελλαδικές" in card
    lst = logged_in.get("/students?q=δαν").text
    assert "Δανάη" in lst


def test_student_form_error_keeps_input(logged_in):
    r = logged_in.post("/students/new", data={"first_name": "Χ", "rate": "λάθος",
                                              "pay_model": "per_session"})
    assert r.status_code == 422 and 'value="Χ"' in r.text


def test_rate_change_and_goal_via_web(logged_in):
    r = logged_in.post("/students/new", data={
        "first_name": "Λέανδρος", "pay_model": "per_session", "rate": "15",
        "unit_minutes": "60", "valid_from": "2026-09-01"}, follow_redirects=False)
    sid = r.headers["location"].rsplit("/", 1)[1]
    page = logged_in.get(f"/students/{sid}").text
    ag_id = page.split("/agreements/")[1].split("/")[0]
    logged_in.post(f"/agreements/{ag_id}/rate", data={"rate": "18", "valid_from": "2027-01-01"})
    logged_in.post(f"/students/{sid}/goals", data={"title": "PCPP1", "status": "preparing"})
    page = logged_in.get(f"/students/{sid}").text
    assert "Ιστορικό τιμών" in page and "18,00 €" in page and "PCPP1" in page
    logged_in.post(f"/students/{sid}/archive")
    assert "Λέανδρος" not in logged_in.get("/students").text


def test_import_flow(logged_in):
    page = logged_in.post("/imports/preview",
                          files={"file": ("m.csv", CSV.encode("utf-8-sig"), "text/csv")})
    assert page.status_code == 200 and "1 από 2" in page.text
    token = page.text.split('name="token" value="')[1].split('"')[0]
    r = logged_in.post("/imports/commit", data={"token": token, "file_name": "m.csv"})
    assert "Εισήχθησαν 1" in r.text
    assert "Άρης" in logged_in.get("/students").text
    bid = re.search(r"/imports/(\d+)/rollback", r.text).group(1)
    r = logged_in.post(f"/imports/{bid}/rollback")
    assert "αναιρέθηκε" in r.text
    assert "Άρης" not in logged_in.get("/students").text


def test_import_rejects_bad_file(logged_in):
    r = logged_in.post("/imports/preview", files={"file": ("x.pdf", b"x", "application/pdf")})
    assert "CSV" in r.text
    assert logged_in.get("/imports/template.csv").status_code == 200


def test_orgs_page_and_group_edit(initialized, logged_in, tmp_path):
    setup = {"activities": [{"name": "ΙΕΚ", "kind": "institutional"}],
             "organizations": [{"name": "ΙΕΚ Τεστ", "activity": "ΙΕΚ",
                                "agreement": {"rate": "13", "unit_minutes": 45,
                                              "pay_day_from": 8, "pay_day_to": 10},
                                "class_groups": [{"name": "Python", "subject": "Python"}]}]}
    f = tmp_path / "setup.json"
    f.write_text(json.dumps(setup, ensure_ascii=False), encoding="utf-8")
    assert cli.main(["setup", str(f)]) == 0
    page = logged_in.get("/orgs").text
    assert "ΙΕΚ Τεστ" in page and "26,00 €" in page
    gid = page.split("/groups/")[1].split("/")[0]
    logged_in.post(f"/groups/{gid}/edit", data={"name": "Python", "calendar_title": "Py",
                                                 "units_per_meeting": "3", "subject": "Python"})
    page = logged_in.get("/orgs").text
    assert "«Py»" in page and "39,00 €" in page
    oid = page.split("/orgs/")[1].split("/")[0]
    logged_in.post(f"/orgs/{oid}/groups", data={"name": "Java", "units_per_meeting": "2"})
    assert "Java" in logged_in.get("/orgs").text


def test_reset_password(initialized, client):
    new = "kainourgios-kodikos-1"
    assert cli.main(["reset-password", "--password", new]) == 0
    r = client.post("/login", data={"username": "kostas", "password": PASSWORD},
                    follow_redirects=False)
    assert r.status_code != 303
    r = client.post("/login", data={"username": "kostas", "password": new},
                    follow_redirects=False)
    assert r.status_code == 303


def test_no_migration_drift(initialized):
    import app.models_all  # noqa: F401
    engine = make_engine(initialized.db_path)
    with engine.connect() as conn:
        ctx = MigrationContext.configure(conn, opts={"render_as_batch": True})
        diff = compare_metadata(ctx, Base.metadata)
    engine.dispose()
    assert diff == []


def test_audit_triggers_survive_migration(factory):
    from sqlalchemy import text
    with factory() as s:
        names = {r[0] for r in s.execute(text(
            "SELECT name FROM sqlite_master WHERE type='trigger'"))}
    assert any("audit" in n for n in names)
