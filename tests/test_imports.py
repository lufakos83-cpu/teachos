"""Βήμα 1: εισαγωγή μαθητών από CSV/Excel."""

from __future__ import annotations

from datetime import date

import pytest
from openpyxl import Workbook

from app.modules.agreements import service as ag
from app.modules.directory import service as d
from app.modules.directory.service import ValidationError
from app.modules.imports import service as imp

CSV = (
    "Όνομα;Επώνυμο;Ανήλικος;Αντικείμενο;Τιμή;Τρόπος πληρωμής;Κύκλος ωρών;Έκπτωση;Στόχοι\n"
    "Άλφα;Α;ναι;ΑΕΠΠ;25;προπληρωμή;12;10;Πανελλαδικές\n"
    "Βήτα;Β;όχι;SQL;25;προπληρωμή;8;0;PCEP=πέτυχε, SQL=προετοιμασία\n"
    "Γάμμα;Γ;;Python;15;ανά μάθημα;;;PCPP1\n"
    "Δέλτα;;;Python;abc;προπληρωμή;6;;\n"
    "Βήτα;Β;;SQL;25;προπληρωμή;8;;\n"
)


def _write(tmp_path, content, name="m.csv", encoding="utf-8-sig"):
    p = tmp_path / name
    p.write_text(content, encoding=encoding)
    return p


def test_preview_flags_errors_and_duplicates(factory, tmp_path):
    with factory() as s:
        pv = imp.validate_rows(s, imp.read_table(_write(tmp_path, CSV)), "m.csv",
                               date(2026, 11, 1))
        assert [r.ok for r in pv.rows] == [True, True, True, False, False]
        assert any("τιμή" in e for e in pv.rows[3].errors)
        assert any("Διπλότυπο" in e for e in pv.rows[4].errors)
        assert pv.rows[0].warnings  # ανήλικος χωρίς γονέα
        assert pv.rows[1].goals == [("PCEP", "passed"), ("SQL", "preparing")]
        assert pv.can_commit


def test_cp1253_and_comma(factory, tmp_path):
    content = "Όνομα,Τιμή,Τρόπος πληρωμής\nΗρώ,25,ανά μάθημα\n"
    with factory() as s:
        table = imp.read_table(_write(tmp_path, content, encoding="cp1253"))
        pv = imp.validate_rows(s, table, "x.csv")
        assert pv.rows[0].values["first_name"] == "Ηρώ" and pv.rows[0].ok


def test_xlsx(factory, tmp_path):
    wb = Workbook()
    ws = wb.active
    ws.append(["Όνομα", "Τιμή", "Τρόπος πληρωμής", "Κύκλος ωρών"])
    ws.append(["Ιφιγένεια", 25, "προπληρωμή", 6])
    p = tmp_path / "m.xlsx"
    wb.save(p)
    with factory() as s:
        pv = imp.validate_rows(s, imp.read_table(p), "m.xlsx")
        assert pv.rows[0].ok and pv.rows[0].values["cycle_minutes"] == 360


def test_missing_required_columns(factory, tmp_path):
    with factory() as s:
        pv = imp.validate_rows(s, imp.read_table(_write(tmp_path, "Επώνυμο\nΧ\n")), "x.csv")
        assert pv.missing_required and not pv.can_commit
        with pytest.raises(ValidationError):
            imp.commit_preview(s, pv)


def test_commit_and_rollback(factory, tmp_path):
    with factory() as s:
        pv = imp.validate_rows(s, imp.read_table(_write(tmp_path, CSV)), "m.csv",
                               date(2026, 11, 1))
        batch = imp.commit_preview(s, pv)
        s.commit()
        assert batch.rows_created == 3
        alpha = d.find_students(s, "Άλφα")[0]
        assert alpha.is_minor
        sm = ag.summarize(ag.agreements_for_student(s, alpha.id)[0], date(2026, 11, 1))
        assert sm.cycle_price_cents == 27000
        # Δεύτερη φορά: όλα διπλότυπα
        pv2 = imp.validate_rows(s, imp.read_table(_write(tmp_path, CSV)), "m.csv")
        assert not pv2.importable
        removed = imp.rollback_batch(s, batch.id)
        s.commit()
        assert removed == 3
        assert d.find_students(s, "", include_archived=True) == []
        with pytest.raises(ValidationError):
            imp.rollback_batch(s, batch.id)


def test_template_roundtrip(factory, tmp_path):
    with factory() as s:
        table = imp.read_table(_write(tmp_path, imp.template_csv(), encoding="utf-8"))
        pv = imp.validate_rows(s, table, "t.csv")
        assert not pv.unknown_columns and pv.rows[0].ok
