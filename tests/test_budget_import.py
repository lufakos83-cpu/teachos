"""Εισαγωγή του εξοδολογίου από Excel (με και χωρίς κωδικό) και πίνακας μήνα."""

from __future__ import annotations

import io
from datetime import date

import pytest
from openpyxl import Workbook

from app.modules.household import importer
from app.modules.household import service as hh
from app.modules.household.models import RecurringItem, Transaction
from app.modules.schedule import service as sch
from tests.test_schedule import NOW, cal, db  # noqa: F401
from tests.test_schedule_web import memkeyring, synced  # noqa: F401

NOV = ([("ΜΙΣΘΟΣ", 1045, 1045), ("ΙΕΚ", 180, 180), ("ΚΟΛΛΕΓΙΟ", 680, 680),
        ("ΧΟΡΧΕ", 90, 90), ("ΔΑΝΑΗ", 270, 270)],
       [("ΕΝΟΙΚΙΟ", 550, 550), ("ELPHOME", 100, 100), ("ΑΜΑΞΙ", 300, 300),
        ("ΠΑΙΔΙΚΟΣ", 270, 270), ("ΕΦΚΑ", 56, 56), ("ΚΛΙΜΑΤΙΣΤΙΚΑ", 50, 50), ("CLAUDE", 24, 24)])
DEC = ([("ΜΙΣΘΟΣ", 1500, 300), ("ΙΕΚ", 364, None), ("ΚΟΛΛΕΓΙΟ2", 200, None),
        ("ΔΑΝΑΗ", 270, None)],
       [("ΕΝΟΙΚΙΟ", 550, None), ("ELPHOME", 170, None), ("ΑΜΑΞΙ", 300, None),
        ("ΠΑΙΔΙΚΟΣ", 270, None), ("ΕΦΚΑ", 56, None), ("BOX", 50, None), ("CLAUDE", 24, None)])


def _sheet(wb, title, data):
    ws = wb.create_sheet(title)
    ws["A1"], ws["B1"], ws["C1"] = "ΠΗΓΗ ΕΣΟΔΟΥ", "ΕΣΟΔΟ", "ΠΛΗΡΩΜΗ"
    ws["E1"], ws["F1"], ws["G1"] = "ΠΗΓΗ ΕΞΟΔΟΥ", "ΕΞΟΔΟ", "ΠΛΗΡΩΜΗ"
    for col, rows in ((1, data[0]), (5, data[1])):
        for i, (n, e, p) in enumerate(rows, start=2):
            ws.cell(i, col, n)
            ws.cell(i, col + 1, e)
            ws.cell(i, col + 2, p)
    ws.cell(27, 1, "ΣΥΝΟΛΟ")
    ws.cell(27, 2, 9999)
    ws.cell(27, 5, "ΣΥΝΟΛΟ")
    ws.cell(28, 4, "ΤΡΕΧΩΝ")


def workbook(password: str | None = None) -> bytes:
    wb = Workbook()
    wb.remove(wb.active)
    _sheet(wb, "ΝΟΕΜΒΡΙΟΣ 2026", NOV)
    _sheet(wb, "ΔΕΚΕΜΒΡΙΟΣ 2026", DEC)
    wb.create_sheet("Σημειώσεις")
    buf = io.BytesIO()
    wb.save(buf)
    data = buf.getvalue()
    if password:
        from msoffcrypto.format.ooxml import OOXMLFile

        out = io.BytesIO()
        OOXMLFile(io.BytesIO(data)).encrypt(password, out)
        data = out.getvalue()
    return data


def test_month_titles():
    assert importer.month_from_title("ΝΟΕΜΒΡΙΟΣ 2026") == "2026-11"
    assert importer.month_from_title("Δεκέμβριος 2026") == "2026-12"
    assert importer.month_from_title("Μάιος 2027") == "2027-05"
    assert importer.month_from_title("Σημειώσεις") is None


def test_encrypted_and_preview(db, cal):  # noqa: F811
    sch.sync(db, cal, now=NOW)  # μαθητές: Δανάη, Λέανδρος (Χόρχε), ΙΕΚ
    data = workbook("mystiko123")
    with pytest.raises(importer.ImportError_):
        importer.decrypt(data, None)
    with pytest.raises(importer.ImportError_):
        importer.decrypt(data, "lathos")
    plain = importer.decrypt(data, "mystiko123")
    pv = importer.preview(db, plain)
    assert [m.key for m in pv.months] == ["2026-11", "2026-12"] and pv.skipped_sheets == ["Σημειώσεις"]
    by = {n.name: n for n in pv.names}
    assert by["ΜΙΣΘΟΣ"].action == "recurring" and by["ΜΙΣΘΟΣ"].category == "Μισθός"
    for teaching in ("ΙΕΚ", "ΚΟΛΛΕΓΙΟ", "ΚΟΛΛΕΓΙΟ2", "ΧΟΡΧΕ", "ΔΑΝΑΗ"):
        assert by[teaching].action == "teaching", teaching
    assert by["ΕΝΟΙΚΙΟ"].category == "Στέγαση" and by["ELPHOME"].category == "Λογαριασμοί"
    assert by["ELPHOME"].variable and not by["ΕΝΟΙΚΙΟ"].variable
    assert by["ΠΑΙΔΙΚΟΣ"].category == "Παιδιά και σχολείο"
    assert by["ΑΜΑΞΙ"].category == "Αυτοκίνητο και καύσιμα"


def test_commit_idempotent(db, cal):  # noqa: F811
    sch.sync(db, cal, now=NOW)
    data = workbook()
    res = importer.commit(db, data, None, {})
    assert res.created == 9  # 8 έξοδα + Μισθός
    items = {r.name: r for r in db.query(RecurringItem)}
    assert items["ΚΛΙΜΑΤΙΣΤΙΚΑ"].end_month == "2026-11"  # μόνο τον Νοέμβριο
    assert items["BOX"].start_month == "2026-12" and items["ELPHOME"].amount_cents == 17000
    assert items["ΜΙΣΘΟΣ"].reliable == 0  # τον Δεκέμβριο ήρθε λιγότερο
    assert res.transactions == 7 + 1 + 1  # Νοε: 7 έξοδα + Μισθός, Δεκ: Μισθός 300
    again = importer.commit(db, data, None, {})
    assert again.created == 0 and again.transactions == 0 and again.already == 9
    sheet = hh.month_sheet(db, "2026-12", today=date(2026, 12, 10))
    diag = next(r for r in sheet.incomes if r.name == "ΜΙΣΘΟΣ")
    assert diag.expected_cents == 150000 and diag.paid_cents == 30000
    assert sheet.expense_expected == (550 + 170 + 300 + 270 + 56 + 50 + 24) * 100
    nov = hh.month_sheet(db, "2026-11", today=date(2026, 12, 10))
    assert nov.expense_paid == (550 + 100 + 300 + 270 + 56 + 50 + 24) * 100
    assert db.query(Transaction).count() == 9


def test_skip_choice(db):  # noqa: F811
    data = workbook()
    pv = importer.preview(db, data)
    key = next(n.key for n in pv.names if n.name == "CLAUDE")
    importer.commit(db, data, None, {key: "skip"})
    assert not db.query(RecurringItem).filter(RecurringItem.name == "CLAUDE").count()


def test_only_selected_months_and_undo(db, cal):  # noqa: F811
    sch.sync(db, cal, now=NOW)
    data = workbook()
    res = importer.commit(db, data, None, {}, only=["2026-12"])
    items = {r.name: r for r in db.query(RecurringItem)}
    assert "ΚΛΙΜΑΤΙΣΤΙΚΑ" not in items  # υπάρχει μόνο τον Νοέμβριο
    assert items["ΕΝΟΙΚΙΟ"].start_month == "2026-12" and items["ΕΝΟΙΚΙΟ"].end_month is None
    assert res.transactions == 1  # μόνο τα 300 € της Μισθού τον Δεκέμβριο
    # μια κανονική πληρωμή μέσα από την εφαρμογή σε σταθερό του Excel
    hh.add_transaction(db, kind="expense", amount="550", on_date=date(2026, 12, 5),
                       recurring_id=items["ΕΝΟΙΚΙΟ"].id, period="2026-12")
    assert importer.imported(db).items == len(items)
    out = importer.undo(db)
    assert out.transactions == 1
    db.expire_all()
    left = db.query(RecurringItem).all()
    assert [r.name for r in left] == ["ΕΝΟΙΚΙΟ"] and left[0].archived_at is not None
    assert db.query(Transaction).count() == 1  # η δική σου πληρωμή μένει
    assert importer.imported(db).items == 0


def test_pages(synced):  # noqa: F811
    import re

    client, _factory, _cal = synced
    r = client.post("/budget/import", files={"file": ("m.xlsx", workbook("pw"))},
                    data={"password": "pw"})
    assert r.status_code == 200 and "Βήμα 2 από 3" in r.text
    assert 'value="2026-12" checked' in r.text and 'value="2026-11" >' in r.text
    token = re.search(r'name="token" value="([^"]+)"', r.text).group(1)
    r = client.post("/budget/import/months", data={"token": token, "months": ["2026-12"]})
    assert "Βήμα 3 από 3" in r.text and "ΚΛΙΜΑΤΙΣΤΙΚΑ" not in r.text
    r = client.post("/budget/import/commit", data={"token": token, "months": ["2026-12"]})
    assert r.status_code == 200 and "νέα σταθερά" in r.text
    page = client.get("/budget/sheet?m=2026-12")
    assert "ΕΝΟΙΚΙΟ" in page.text and "Τρέχων" in page.text
    page = client.get("/budget/import")
    assert "Υπάρχει ήδη εισαγωγή" in page.text
    client.post("/budget/import/undo")
    assert "Υπάρχει ήδη εισαγωγή" not in client.get("/budget/import").text
    bad = client.post("/budget/import", files={"file": ("m.xlsx", workbook("pw"))},
                      data={"password": "x"})
    assert "Λάθος κωδικός" in bad.text


def test_default_month_and_reset(db, cal):  # noqa: F811
    from app.modules.household.importer import Month

    ms = [Month("2026-10", "a"), Month("2026-11", "b"), Month("2026-12", "c"),
          Month("2027-01", "d")]
    assert importer.default_month(ms, date(2026, 12, 5)) == "2026-12"
    assert importer.default_month(ms[:2] + ms[3:], date(2026, 12, 5)) == "2026-11"
    sch.sync(db, cal, now=NOW)
    importer.commit(db, workbook(), None, {})  # όλοι οι μήνες, κατά λάθος
    hh.add_transaction(db, kind="expense", amount="5", description="καφές")
    out = importer.reset_all(db)
    assert out.items and db.query(Transaction).count() == 0
    assert db.query(RecurringItem).count() == 0
    importer.commit(db, workbook(), None, {}, only=["2026-12"])
    assert {r.start_month for r in db.query(RecurringItem)} == {"2026-12"}


def test_reimport_after_undo_starts_from_selected_month(db, cal):  # noqa: F811
    sch.sync(db, cal, now=NOW)
    importer.commit(db, workbook(), None, {})  # Νοέμβριος και Δεκέμβριος
    item = db.query(RecurringItem).filter(RecurringItem.name == "ΕΝΟΙΚΙΟ").one()
    hh.add_transaction(db, kind="expense", amount="550", recurring_id=item.id,
                       period="2026-12", on_date=date(2026, 12, 4))
    importer.undo(db)  # το ΕΝΟΙΚΙΟ αρχειοθετείται (έχει δική σου πληρωμή)
    importer.commit(db, workbook(), None, {}, only=["2026-12"])
    active = db.query(RecurringItem).filter(RecurringItem.archived_at.is_(None)).all()
    assert {r.start_month for r in active} == {"2026-12"}
    assert len([r for r in active if r.name == "ΕΝΟΙΚΙΟ"]) == 1


def test_reset_page(synced):  # noqa: F811
    client, factory, _cal = synced
    client.post("/budget/tx", data={"kind": "expense", "amount": "5", "description": "x"})
    assert "Μηδενισμός" in client.get("/budget/import").text
    client.post("/budget/reset", data={"confirm": "λάθος"})
    with factory() as s:
        assert s.query(Transaction).count() == 1
    client.post("/budget/reset", data={"confirm": "ΜΗΔΕΝΙΣΜΟΣ"})
    with factory() as s:
        assert s.query(Transaction).count() == 0
