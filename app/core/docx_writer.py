"""Μετατροπή απλού Markdown σε Word (.docx), για ό,τι σώζει το Claude ως έγγραφο.

Υποστηρίζει: επικεφαλίδες (#), παραγράφους, λίστες (-, *, 1.), μπλοκ κώδικα (```),
πίνακες (| α | β |), έντονα (**x**), πλάγια (*x*) και κώδικα μέσα στο κείμενο (`x`).
"""

from __future__ import annotations

import io
import re

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn
from docx.shared import Pt, RGBColor

_INLINE = re.compile(r"(\*\*[^*]+\*\*|`[^`]+`|\*[^*\s][^*]*\*)")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")


def _runs(par, text: str) -> None:  # noqa: ANN001
    for part in _INLINE.split(text):
        if not part:
            continue
        if part.startswith("**") and part.endswith("**"):
            par.add_run(part[2:-2]).bold = True
        elif part.startswith("`") and part.endswith("`"):
            r = par.add_run(part[1:-1])
            r.font.name = "Consolas"
            r.font.color.rgb = RGBColor(0x8A, 0x1C, 0x1C)
        elif part.startswith("*") and part.endswith("*") and len(part) > 2:
            par.add_run(part[1:-1]).italic = True
        else:
            par.add_run(part)


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _code_block(doc, lines: list[str]) -> None:  # noqa: ANN001
    par = doc.add_paragraph()
    par.paragraph_format.space_after = Pt(6)
    shading = par._p.get_or_add_pPr()
    shd = shading.makeelement(qn("w:shd"), {qn("w:val"): "clear", qn("w:color"): "auto",
                                            qn("w:fill"): "F2F2F2"})
    shading.append(shd)
    for i, line in enumerate(lines):
        r = par.add_run(line)
        r.font.name = "Consolas"
        r.font.size = Pt(10)
        if i < len(lines) - 1:
            r.add_break()


def markdown_to_docx(text: str, title: str | None = None) -> bytes:
    doc = Document()
    normal = doc.styles["Normal"]
    normal.font.name = "Calibri"
    normal.font.size = Pt(11)
    if title:
        h = doc.add_heading(title, level=0)
        h.alignment = WD_ALIGN_PARAGRAPH.CENTER
    lines = text.replace("\r\n", "\n").split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if stripped.startswith("```"):
            block = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                block.append(lines[i])
                i += 1
            _code_block(doc, block)
            i += 1
            continue
        if stripped.startswith("|") and i + 1 < len(lines) and _TABLE_SEP.match(lines[i + 1]):
            header = _cells(line)
            rows = []
            i += 2
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append(_cells(lines[i]))
                i += 1
            table = doc.add_table(rows=1 + len(rows), cols=len(header))
            table.style = "Table Grid"
            for c, val in enumerate(header):
                cell = table.rows[0].cells[c]
                cell.text = ""
                cell.paragraphs[0].add_run(val).bold = True
            for r, row in enumerate(rows, 1):
                for c in range(len(header)):
                    cell = table.rows[r].cells[c]
                    cell.text = ""
                    _runs(cell.paragraphs[0], row[c] if c < len(row) else "")
            doc.add_paragraph()
            continue
        m = re.match(r"^(#{1,4})\s+(.*)$", stripped)
        if m:
            doc.add_heading(m.group(2), level=len(m.group(1)))
        elif re.match(r"^[-*]\s+", stripped):
            _runs(doc.add_paragraph(style="List Bullet"), re.sub(r"^[-*]\s+", "", stripped))
        elif re.match(r"^\d+[.)]\s+", stripped):
            _runs(doc.add_paragraph(style="List Number"), re.sub(r"^\d+[.)]\s+", "", stripped))
        elif stripped in ("---", "***"):
            doc.add_page_break()
        elif stripped:
            _runs(doc.add_paragraph(), stripped)
        i += 1
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()
