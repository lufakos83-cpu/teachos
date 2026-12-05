"""Βήμα 3: σελίδες οικονομικών."""

from __future__ import annotations

import re

from tests.test_schedule_web import synced  # noqa: F401


def _ids(page, pattern):
    return re.findall(pattern, page)


def test_finance_requires_login(client):
    for path in ("/finance", "/finance/start", "/finance/payments"):
        assert client.get(path, follow_redirects=False).status_code == 303


def test_start_then_due_then_pay(synced):  # noqa: F811
    client, _f, _cal = synced
    page = client.get("/finance").text
    assert "Ξεκίνα από εδώ" in page
    form = client.get("/finance/start").text
    ag_ids = _ids(form, r'name="use_(\d+)"')
    org_ids = _ids(form, r'name="orguse_(\d+)"')
    assert len(ag_ids) == 2 and len(org_ids) == 1
    data = {}
    for i in ag_ids:
        data[f"use_{i}"] = "on"
        data[f"from_{i}"] = "2026-01-01"
        data[f"hours_{i}"] = "0"
        data[f"owed_{i}"] = "15"
    data[f"orguse_{org_ids[0]}"] = "on"
    data[f"org_{org_ids[0]}"] = "2026-01"
    r = client.post("/finance/start", data=data)
    assert "Αποθηκεύτηκαν 3" in r.text
    page = client.get("/finance").text
    assert "Ξεκίνα από εδώ" not in page
    assert "Νέος κύκλος: 300,00 €" in page  # Δανάη με 0 ώρες
    assert "Χρωστάει 15,00 €" in page        # Λέανδρος
    dash = client.get("/").text
    assert "Πληρωμές" in dash and "300,00 €" in dash
    ag = re.search(r'Δανάη</strong>.*?/payments/new\?agreement=(\d+)', dash, re.DOTALL)
    assert ag
    pay = client.get(f"/payments/new?agreement={ag.group(1)}").text
    assert 'value="300,00"' in pay and 'value="12"' in pay
    r = client.post("/payments/new", data={"agreement": ag.group(1), "amount": "300",
                                           "paid_on": "2026-01-02", "hours": "12",
                                           "method": "cash", "back": "/finance"})
    assert "καταχωρίστηκε" in r.text
    assert "Έχουν μείνει 12 από τις 12" in r.text
    again = client.post("/finance/start", data=data)
    assert "Δεν υπήρξε καμία αλλαγή" in again.text


def test_org_payment_and_void(synced):  # noqa: F811
    client, _f, _cal = synced
    form = client.get("/finance/start").text
    oid = _ids(form, r'name="orguse_(\d+)"')[0]
    client.post("/finance/start", data={f"orguse_{oid}": "on", f"org_{oid}": "2026-01"})
    page = client.get(f"/payments/new?org={oid}").text
    assert "Για τον μήνα" in page
    month = re.search(r'<option value="(\d{4}-\d{2})" selected', page).group(1)
    r = client.post("/payments/new", data={"org": oid, "amount": "26", "paid_on": "2026-01-02",
                                           "kind": "lesson", "period": month, "settles": "on",
                                           "method": "bank", "back": "/finance"})
    assert "καταχωρίστηκε" in r.text
    lst = client.get("/finance/payments?month=2026-01").text
    assert "26,00 €" in lst
    pid = re.search(r"/payments/(\d+)/void", lst).group(1)
    client.post(f"/payments/{pid}/void", data={"reason": "δοκιμή",
                                               "back": "/finance/payments?month=2026-01"})
    lst = client.get("/finance/payments?month=2026-01").text
    assert "ακυρώθηκε: δοκιμή" in lst and "Σύνολο: 0,00 €" in lst


def test_payment_errors(synced):  # noqa: F811
    client, _f, _cal = synced
    form = client.get("/finance/start").text
    oid = _ids(form, r'name="orguse_(\d+)"')[0]
    r = client.post("/payments/new", data={"org": oid, "amount": "όχι", "back": "/finance"})
    assert r.status_code == 422
    assert client.get("/payments/new").status_code == 400
    assert client.get("/payments/new?agreement=999").status_code == 404
    r = client.post("/payments/new", data={"org": oid, "amount": "10", "back": "//evil.com",
                                           "period": "2026-11", "kind": "lesson",
                                           "paid_on": "2026-11-01"}, follow_redirects=False)
    assert r.headers["location"] == "/finance"


def test_finance_page_chart(synced):  # noqa: F811
    client, _f, _cal = synced
    page = client.get("/finance").text
    assert "Έσοδα τελευταίων μηνών" in page and 'class="chart"' in page
