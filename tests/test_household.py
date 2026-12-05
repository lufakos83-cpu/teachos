"""Βήμα 14: προσωπικά οικονομικά."""

from __future__ import annotations

from datetime import date

import pytest

from app.modules.household import service as hh
from app.modules.household.models import BudgetCategory
from app.modules.notify import service as ntf
from app.modules.schedule import service as sch
from tests.test_schedule import NOW, cal, db  # noqa: F401
from tests.test_schedule_web import memkeyring, synced  # noqa: F401

TODAY = date(2026, 12, 15)


def _cat(db, name):  # noqa: F811
    hh.ensure_categories(db)
    return db.query(BudgetCategory).filter(BudgetCategory.name == name).one().id


def test_parse_cents():
    assert hh.parse_cents("1.234,50") == 123450
    assert hh.parse_cents("42,5") == 4250 and hh.parse_cents("42.5") == 4250
    assert hh.parse_cents("€ 600") == 60000
    with pytest.raises(hh.BudgetError):
        hh.parse_cents("abc")


def test_recurring_schedule(db):  # noqa: F811
    rent = hh.save_recurring(db, None, kind="expense", name="Ενοίκιο", amount="600",
                             category_id=_cat(db, "Στέγαση"), every_months=1, due_day=5,
                             start_month="2026-09")
    ins = hh.save_recurring(db, None, kind="expense", name="Ασφάλεια αυτοκινήτου", amount="240",
                            category_id=None, every_months=6, due_day=31, start_month="2026-08")
    assert hh.months_due(rent, "2026-12") and not hh.months_due(rent, "2026-08")
    assert hh.months_due(ins, "2027-02") and not hh.months_due(ins, "2026-12")
    assert hh.due_date(ins, "2027-02") == date(2027, 2, 28)


def test_month_plan_gap_and_arrears(db, cal):  # noqa: F811
    sch.sync(db, cal, now=NOW)
    hh.save_recurring(db, None, kind="expense", name="Ενοίκιο", amount="600",
                      category_id=_cat(db, "Στέγαση"), every_months=1, due_day=5,
                      start_month="2026-09")
    hh.save_recurring(db, None, kind="expense", name="ΔΕΗ", amount="90", category_id=None,
                      every_months=1, due_day=20, start_month="2026-09", variable=True)
    bd = hh.save_recurring(db, None, kind="income", name="Μισθός", amount="800",
                           category_id=_cat(db, "Μισθός"), every_months=1, due_day=5,
                           start_month="2026-10", reliable=False)
    hh.set_savings_target(db, "100")
    hh.add_transaction(db, kind="expense", amount="60", on_date=date(2026, 12, 3),
                       category_id=_cat(db, "Σούπερ μάρκετ"), description="Σούπερ μάρκετ")
    # Πληρώθηκε το ενοίκιο, η ΔΕΗ ήρθε μικρότερη (μεταβλητή: θεωρείται εξοφλημένη)
    rent_id = hh.recurring(db, "expense")[0].id
    hh.add_transaction(db, kind="expense", amount="600", on_date=date(2026, 12, 5),
                       recurring_id=rent_id, period="2026-12")
    plan = hh.month_plan(db, "2026-12", today=TODAY)
    rent = next(ln for ln in plan.bills if ln.item.name == "Ενοίκιο")
    dei = next(ln for ln in plan.bills if ln.item.name == "ΔΕΗ")
    assert rent.done and dei.status == "open"
    assert plan.bills_total == 69000 and plan.spent_extra == 6000
    # Η Μισθός αργεί: Οκτ, Νοε, Δεκ (μετά τις 5+3) δεν έχουν μπει
    assert [ln.key for ln in plan.arrears[0].lines] == ["2026-10", "2026-11", "2026-12"]
    assert plan.arrears[0].total_cents == 240000
    assert plan.uncertain_income_cents == 80000
    # χρειάζομαι: σταθερά 690 + μεταβλητά 60 + αποταμίευση 100 = 850 €
    assert plan.needed_cents == 85000
    assert plan.gap_cents == 85000 - plan.teaching_expected_cents
    # Μερική πληρωμή της Β' για τον Οκτώβριο
    hh.add_transaction(db, kind="income", amount="500", on_date=date(2026, 12, 10),
                       recurring_id=bd.id, period="2026-10")
    plan = hh.month_plan(db, "2026-12", today=TODAY)
    assert plan.arrears[0].total_cents == 190000  # 300 + 800 + 800
    assert hh.by_category(plan)[0][0] == "Στέγαση"


def test_notifications_for_bills(db, cal):  # noqa: F811
    sch.sync(db, cal, now=NOW)  # NOW: 30/11 12:00
    hh.save_recurring(db, None, kind="expense", name="Νερό", amount="30", category_id=None,
                      every_months=1, due_day=1, start_month="2026-11")
    hh.save_recurring(db, None, kind="expense", name="Κινητό", amount="25", category_id=None,
                      every_months=1, due_day=28, start_month="2026-11")
    hh.save_recurring(db, None, kind="income", name="Μισθός", amount="800",
                      category_id=None, every_months=1, due_day=5, start_month="2026-10",
                      reliable=False)
    keys = {n.key: n for n in ntf.compute(db, NOW)}
    late = [n for n in keys.values() if n.kind == "bill_due" and "Κινητό" in n.title]
    assert late and "Έληξε" in late[0].body
    assert any(n.kind == "income_late" and "Μισθός" in n.title for n in keys.values())


def test_pages(synced):  # noqa: F811
    client, factory, _cal = synced
    page = client.get("/budget")
    assert page.status_code == 200 and "Ξεκίνα από εδώ" in page.text
    with factory() as s:
        cat = _cat(s, "Στέγαση")
        s.commit()
    client.post("/budget/recurring", data={"kind": "expense", "name": "Ενοίκιο", "amount": "600",
                                           "category_id": str(cat), "every_months": "1",
                                           "due_day": "5", "start_month": "2026-09"})
    client.post("/budget/recurring", data={"kind": "income", "name": "Μισθός",
                                           "amount": "800", "every_months": "1", "due_day": "5",
                                           "start_month": "2026-10", "unreliable": "1"})
    setup = client.get("/budget/setup")
    assert "Ενοίκιο" in setup.text and "αργεί συνήθως" in setup.text
    page = client.get("/budget")
    assert "Ενοίκιο" in page.text and "Σου χρωστάνε" in page.text
    client.post("/budget/tx", data={"kind": "expense", "amount": "12,40",
                                    "category_id": str(cat), "description": "Καφές"})
    assert "Καφές" in client.get("/budget").text
    client.post("/budget/savings", data={"amount": "150"})
    client.post("/budget/categories", data={"name": "Κατοικίδια", "kind": "expense"})
    assert "Κατοικίδια" in client.get("/budget/setup").text
    assert client.get("/budget?m=2026-01").status_code == 200
    assert client.get("/budget?m=garbage").status_code == 200
    assert "Ο μήνας μου" in client.get("/finance").text


def test_teaching_cash_basis(db, cal):  # noqa: F811
    """Ο οργανισμός πληρώνει τον Δεκέμβριο τα μαθήματα του Νοεμβρίου."""
    from app.modules.finance import service as fin
    from app.modules.schedule.models import Lesson

    sch.sync(db, cal, now=NOW)
    sch.complete_past_lessons(db, NOW)
    iek = db.query(Lesson).filter(Lesson.class_group_id.is_not(None)).first()
    org = iek.class_group.organization
    nov = {r.name: r for r in hh.teaching_cash(db, "2026-11", today=date(2026, 11, 30))}
    dec = {r.name: r for r in hh.teaching_cash(db, "2026-12", today=date(2026, 11, 30))}
    value = sch.lesson_value_cents(iek)
    assert org.name not in nov or nov[org.name].expected_cents == 0
    assert dec[org.name].expected_cents >= value and "νοέμβριος" in dec[org.name].note
    fin.record_payment(db, organization_id=org.id, amount_cents=value,
                       paid_on=date(2026, 12, 2), period="2026-11")
    dec = {r.name: r for r in hh.teaching_cash(db, "2026-12", today=date(2026, 12, 3))}
    assert dec[org.name].paid_cents == value


def test_income_entry_page(synced):  # noqa: F811
    client, factory, _cal = synced
    client.post("/budget/recurring", data={"kind": "income", "name": "Μισθός",
                                           "amount": "800", "every_months": "1", "due_day": "5",
                                           "start_month": "2026-10", "unreliable": "1"})
    page = client.get("/budget")
    assert "Καταχώριση εσόδου" in page.text and "Σου χρωστάνε" in page.text
    assert "Οκτώβριος 2026" in page.text
    with factory() as s:
        item = hh.recurring(s, "income")[0]
        iid = item.id
    client.post("/budget/pay", data={"recurring_id": str(iid), "period": "2026-10",
                                     "amount": "800", "on_date": "2026-12-01"})
    client.post("/budget/pay", data={"recurring_id": str(iid), "period": "2026-11",
                                     "amount": "250", "on_date": "2026-12-02"})
    with factory() as s:
        a = hh.arrears(s, date(2026, 12, 15))[0]
        assert [ln.key for ln in a.lines] == ["2026-11", "2026-12"]
        assert a.total_cents == 55000 + 80000
        from app.modules.household.models import Transaction

        assert {t.kind for t in s.query(Transaction)} == {"income"}
    client.post("/budget/tx", data={"kind": "income", "amount": "50", "description": "Δώρο"})
    with factory() as s:
        assert s.query(Transaction).filter(Transaction.description == "Δώρο").one().kind == "income"


def test_month_override_and_partial(db):  # noqa: F811
    dei = hh.save_recurring(db, None, kind="expense", name="ΔΕΗ", amount="170", category_id=None,
                            every_months=1, due_day=20, start_month="2026-10", variable=True)
    today = date(2026, 12, 5)
    hh.set_month_amount(db, dei.id, "2026-12", 13200)
    ln = hh.make_line(db, dei, "2026-12", today)
    assert ln.expected_cents == 13200 and ln.status == "open"
    hh.add_transaction(db, kind="expense", amount="100", recurring_id=dei.id, period="2026-12",
                       on_date=date(2026, 12, 3))
    ln = hh.make_line(db, dei, "2026-12", today)
    assert ln.status == "partial" and ln.remaining_cents == 3200  # με ειδικό ποσό: ακριβής
    hh.add_transaction(db, kind="expense", amount="32", recurring_id=dei.id, period="2026-12",
                       on_date=date(2026, 12, 4))
    assert hh.make_line(db, dei, "2026-12", today).done
    tx = hh.line_payments(db, dei.id, "2026-12")[0]
    hh.update_transaction(db, tx.id, "90", None)
    assert hh.make_line(db, dei, "2026-12", today).remaining_cents == 1000
    # δεν ισχύει
    hh.set_month_amount(db, dei.id, "2027-01", 0)
    assert hh.make_line(db, dei, "2027-01", today).status == "na"
    # νέο συνηθισμένο ποσό από Φεβρουάριο: οι παλιοί μήνες κρατούν τα 170
    hh.set_month_amount(db, dei.id, "2027-02", 9000, also_future=True)
    assert dei.amount_cents == 9000
    assert hh.make_line(db, dei, "2026-11", today).expected_cents == 17000
    assert hh.make_line(db, dei, "2027-03", today).expected_cents == 9000
    hh.set_month_amount(db, dei.id, "2026-12", None)  # επαναφορά στο συνηθισμένο (τώρα 90)
    assert hh.make_line(db, dei, "2026-12", today).expected_cents == 9000


def test_detail_pages(synced):  # noqa: F811
    client, factory, _cal = synced
    client.post("/budget/recurring", data={"kind": "expense", "name": "ΔΕΗ", "amount": "170",
                                           "every_months": "1", "due_day": "20",
                                           "start_month": "2026-12"})
    with factory() as s:
        iid = hh.recurring(s)[0].id
    page = client.get(f"/budget/line/{iid}/2026-12")
    assert page.status_code == 200 and "Ποσό για" in page.text
    client.post(f"/budget/line/{iid}/2026-12/amount", data={"amount": "132", "action": "set"})
    client.post("/budget/pay", data={"recurring_id": str(iid), "period": "2026-12",
                                     "amount": "100", "on_date": "2026-12-01"})
    page = client.get(f"/budget/line/{iid}/2026-12")
    assert "132,00" in page.text and "32,00" in page.text and "Μερικώς" in page.text
    sheet = client.get("/budget/sheet?m=2026-12")
    assert f"/budget/line/{iid}/2026-12" in sheet.text and "Εισαγωγή από Excel" in sheet.text
    client.post("/budget/tx", data={"kind": "expense", "amount": "12", "description": "καφές"})
    sheet = client.get("/budget/sheet")
    assert "/budget/extra/expense/" in sheet.text
    import re

    url = re.search(r'href="(/budget/teach/[so]/\d+/\d{4}-\d{2})"', sheet.text)
    if url:
        assert client.get(url.group(1)).status_code == 200
    extra = re.search(r'href="(/budget/extra/expense/\d+/\d{4}-\d{2})"', sheet.text).group(1)
    assert "καφές" in client.get(extra).text
