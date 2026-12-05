"""Ο πίνακας του μήνα ως αρχείο Excel (για λήψη ή για συνημμένο σε email)."""

from __future__ import annotations

import io

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

from app.modules.household.service import Sheet

EUR = '#,##0.00 "€"'
HEAD = PatternFill("solid", fgColor="5B5BD6")
SECTION = PatternFill("solid", fgColor="EEEEFA")
THIN = Side(style="thin", color="D0D0E0")


def file_name(sheet: Sheet) -> str:
    return f"Οικονομικά {sheet.label}.xlsx"


def sheet_xlsx(sheet: Sheet) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = sheet.key
    ws["A1"] = f"Οικονομικά {sheet.label}"
    ws["A1"].font = Font(size=15, bold=True)
    headers = ["Περιγραφή", "Αναμενόμενο", "Πληρώθηκε", "Υπόλοιπο", "Σημείωση"]
    row = 3

    def section(title: str, rows, total_label: str) -> int:  # noqa: ANN001
        nonlocal row
        ws.cell(row, 1, title).font = Font(size=12, bold=True)
        row += 1
        for c, h in enumerate(headers, 1):
            cell = ws.cell(row, c, h)
            cell.font, cell.fill = Font(bold=True, color="FFFFFF"), HEAD
        row += 1
        first = row
        for r in rows:
            ws.cell(row, 1, r.name)
            ws.cell(row, 2, r.expected_cents / 100)
            ws.cell(row, 3, r.paid_cents / 100)
            ws.cell(row, 4, f"=MAX(B{row}-C{row},0)")
            ws.cell(row, 5, r.note or "")
            for c in range(1, 6):
                ws.cell(row, c).border = Border(bottom=THIN)
            row += 1
        last = row - 1
        ws.cell(row, 1, total_label).font = Font(bold=True)
        for c, col in ((2, "B"), (3, "C"), (4, "D")):
            cell = ws.cell(row, c, f"=SUM({col}{first}:{col}{last})" if last >= first else 0)
            cell.font = Font(bold=True)
        for c in range(1, 6):
            ws.cell(row, c).fill = SECTION
        total_row = row
        row += 2
        return total_row

    t_in = section("Έσοδα", sheet.incomes, "Σύνολο εσόδων")
    t_out = section("Έξοδα", sheet.expenses, "Σύνολο εξόδων")
    ws.cell(row, 1, "Διαφορά (αναμενόμενα έσοδα μείον έξοδα)").font = Font(bold=True)
    ws.cell(row, 2, f"=B{t_in}-B{t_out}").font = Font(bold=True)
    ws.cell(row + 1, 1, "Τρέχον (μπήκαν μείον πληρώθηκαν)").font = Font(bold=True)
    ws.cell(row + 1, 3, f"=C{t_in}-C{t_out}").font = Font(bold=True)
    for r in ws.iter_rows(min_row=3, min_col=2, max_col=4):
        for cell in r:
            cell.number_format = EUR
    widths = {"A": 42, "B": 15, "C": 15, "D": 15, "E": 22}
    for col, w in widths.items():
        ws.column_dimensions[col].width = w
    ws["A1"].alignment = Alignment(vertical="center")
    ws.freeze_panes = "A3"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
