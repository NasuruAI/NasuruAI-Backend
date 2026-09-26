"""Rendering CV and cover-letter content to PDF (reportlab) and DOCX (python-docx).

Plain, polished and readable by applicant-tracking systems: one column (the
German Lebenslauf uses its customary date column), real text rather than
images, dark text on white, no photo.
"""

from __future__ import annotations

import io
from xml.sax.saxutils import escape

from docx import Document
from docx.document import Document as DocxDocument
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.shared import Cm, Pt, RGBColor
from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4, letter
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import (
    HRFlowable,
    KeepTogether,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from .documents import SECTION_KEYS

INK = colors.HexColor("#111827")
MUTED = colors.HexColor("#4B5563")
RULE = colors.HexColor("#D1D5DB")

_NAME = ParagraphStyle("name", fontName="Helvetica-Bold", fontSize=18, leading=22, textColor=INK)
_CONTACT = ParagraphStyle("contact", fontName="Helvetica", fontSize=9, leading=12, textColor=MUTED)
_HEADING = ParagraphStyle(
    "heading", fontName="Helvetica-Bold", fontSize=10.5, leading=14, textColor=INK, spaceBefore=8
)
_BODY = ParagraphStyle("body", fontName="Helvetica", fontSize=9.5, leading=13, textColor=INK)
_STRONG = ParagraphStyle("strong", parent=_BODY, fontName="Helvetica-Bold")
_SMALL = ParagraphStyle("small", parent=_BODY, fontSize=9, textColor=MUTED)
_RIGHT = ParagraphStyle("right", parent=_SMALL, alignment=TA_RIGHT)
_BULLET = ParagraphStyle("bullet", parent=_BODY, leftIndent=10, bulletIndent=2)
_TITLE = ParagraphStyle("title", fontName="Helvetica-Bold", fontSize=13, leading=16, textColor=MUTED)


def _p(text: str, style) -> Paragraph:
    return Paragraph(escape(text or ""), style)


def _section(story: list, heading: str) -> None:
    story.append(_p(heading.upper(), _HEADING))
    story.append(HRFlowable(width="100%", thickness=0.6, color=RULE, spaceBefore=1, spaceAfter=4))


def _two_column(left: list, right: list, widths) -> Table:
    table = Table([[left, right]], colWidths=widths)
    table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ]
        )
    )
    return table


def _visible(bullets: list) -> list[str]:
    """Only the bullets the candidate has kept on. Old content (plain
    strings, before bullets carried an id) shows every one, unchanged."""
    return [
        b["text"] if isinstance(b, dict) else b
        for b in bullets
        if not isinstance(b, dict) or b.get("included", True)
    ]


def _entries(story: list, items: list[dict], tabular: bool, width: float, *, kind: str) -> None:
    for item in items:
        if kind == "experience":
            head = f"{item['title']}, {item['employer']}"
            sub, bullets = item.get("place", ""), _visible(item.get("bullets", []))
        else:
            head = item["qualification"]
            sub, bullets = ", ".join(p for p in [item["institution"], item.get("detail", "")] if p), []
        body = [_p(head, _STRONG)] + ([_p(sub, _SMALL)] if sub else [])
        body += [Paragraph(escape(bullet), _BULLET, bulletText="•") for bullet in bullets]
        if tabular:
            story.append(_two_column([_p(item["dates"], _SMALL)], body, [32 * mm, width - 32 * mm]))
        else:
            head_row = _two_column(
                [_p(head, _STRONG)], [_p(item["dates"], _RIGHT)], [width - 45 * mm, 45 * mm]
            )
            story.append(KeepTogether([head_row, *body[1:], Spacer(1, 3)]))


def _cv_section_pdf(
    key: str, content: dict, story: list, headings: dict, tabular: bool, width: float
) -> None:
    if key == "summary" and content.get("summary"):
        _section(story, headings["profile"])
        story.append(_p(content["summary"], _BODY))
    elif key == "experience" and content.get("experience"):
        _section(story, headings["experience"])
        _entries(story, content["experience"], tabular, width, kind="experience")
    elif key == "education" and content.get("education"):
        _section(story, headings["education"])
        _entries(story, content["education"], tabular, width, kind="education")
    elif key == "skills" and content.get("skills"):
        _section(story, headings["skills"])
        story.append(_p(", ".join(content["skills"]), _BODY))
    elif key == "certifications" and content.get("certifications"):
        _section(story, headings["certifications"])
        story += [Paragraph(escape(item), _BULLET, bulletText="•") for item in content["certifications"]]
    elif key == "languages" and content.get("languages"):
        _section(story, headings["languages"])
        story.append(_p(", ".join(content["languages"]), _BODY))


def cv_pdf(content: dict, paper: str) -> tuple[bytes, int]:
    buffer = io.BytesIO()
    size = A4 if paper == "A4" else letter
    margin = 16 * mm
    doc = SimpleDocTemplate(
        buffer,
        pagesize=size,
        leftMargin=margin,
        rightMargin=margin,
        topMargin=margin,
        bottomMargin=margin,
        title=content.get("title", "CV"),
        author=content.get("name", ""),
    )
    width = size[0] - 2 * margin
    headings = content["headings"]
    tabular = content.get("tabular", False)
    story: list = []
    if content.get("format") == "de":
        story.append(_p(content["title"], _TITLE))
    story += [
        _p(content["name"], _NAME),
        _p("  ·  ".join(content.get("contact", [])), _CONTACT),
        Spacer(1, 6),
    ]
    if content.get("personal"):
        _section(story, headings["personal"])
        for label, value in content["personal"]:
            story.append(_two_column([_p(label, _SMALL)], [_p(value, _BODY)], [38 * mm, width - 38 * mm]))
    # The candidate's own order (web.md §9: "sections on the left, reorder by drag").
    for key in content.get("section_order") or SECTION_KEYS:
        _cv_section_pdf(key, content, story, headings, tabular, width)
    if content.get("place_and_date"):
        # Place, date and name stay together: a name alone on a new page looks broken.
        story.append(
            KeepTogether(
                [
                    Spacer(1, 18),
                    _p(content["place_and_date"], _BODY),
                    Spacer(1, 16),
                    _p(content["name"], _SMALL),
                ]
            )
        )
    doc.build(story)
    return buffer.getvalue(), doc.page


def letter_pdf(content: dict, paper: str) -> tuple[bytes, int]:
    buffer = io.BytesIO()
    size = A4 if paper == "A4" else letter
    margin = 22 * mm
    doc = SimpleDocTemplate(
        buffer,
        pagesize=size,
        leftMargin=margin,
        rightMargin=margin,
        topMargin=margin,
        bottomMargin=margin,
        title=content["subject"],
        author=content.get("name", ""),
    )
    story = [
        _p(content["name"], _NAME),
        _p("  ·  ".join(content.get("contact", [])), _CONTACT),
        Spacer(1, 18),
        _p(content["date"], _BODY),
        Spacer(1, 6),
        _p(content["recipient"], _BODY),
        Spacer(1, 12),
        _p(content["subject"], _STRONG),
        Spacer(1, 10),
        _p(content["salutation"], _BODY),
        Spacer(1, 6),
    ]
    for paragraph in content["paragraphs"]:
        story += [_p(paragraph, _BODY), Spacer(1, 7)]
    story += [Spacer(1, 6), _p(content["closing"], _BODY), Spacer(1, 22), _p(content["name"], _BODY)]
    doc.build(story)
    return buffer.getvalue(), doc.page


# ---------------------------------------------------------------------------
# DOCX
# ---------------------------------------------------------------------------


def _docx_base(paper: str) -> DocxDocument:
    document = Document()
    section = document.sections[0]
    if paper == "A4":
        section.page_width, section.page_height = Cm(21.0), Cm(29.7)
    else:
        section.page_width, section.page_height = Cm(21.59), Cm(27.94)
    for side in ("left_margin", "right_margin", "top_margin", "bottom_margin"):
        setattr(section, side, Cm(1.8))
    style = document.styles["Normal"]
    style.font.name, style.font.size = "Calibri", Pt(10.5)
    style.font.color.rgb = RGBColor(0x11, 0x18, 0x27)
    return document


def _run(paragraph, text: str, *, bold=False, size=None, muted=False):
    run = paragraph.add_run(text)
    run.bold = bold
    if size:
        run.font.size = Pt(size)
    if muted:
        run.font.color.rgb = RGBColor(0x4B, 0x55, 0x63)
    return run


def _docx_heading(document, text: str) -> None:
    paragraph = document.add_paragraph()
    paragraph.paragraph_format.space_before = Pt(8)
    _run(paragraph, text.upper(), bold=True, size=10.5)


def _docx_entries(document, items: list[dict], tabular: bool, *, kind: str) -> None:
    for item in items:
        if kind == "experience":
            head, sub, bullets = (
                f"{item['title']}, {item['employer']}",
                item.get("place", ""),
                _visible(item.get("bullets", [])),
            )
        else:
            head = item["qualification"]
            sub, bullets = ", ".join(p for p in [item["institution"], item.get("detail", "")] if p), []
        if tabular:
            table = document.add_table(rows=1, cols=2)
            table.alignment = WD_TABLE_ALIGNMENT.LEFT
            table.columns[0].width, table.columns[1].width = Cm(3.4), Cm(14)
            left, right = table.rows[0].cells
            left.width, right.width = Cm(3.4), Cm(14)
            _run(left.paragraphs[0], item["dates"], muted=True, size=9.5)
            _run(right.paragraphs[0], head, bold=True)
            if sub:
                _run(right.add_paragraph(), sub, muted=True, size=9.5)
            for bullet in bullets:
                right.add_paragraph(bullet, style="List Bullet")
        else:
            paragraph = document.add_paragraph()
            _run(paragraph, head, bold=True)
            _run(paragraph, f"   {item['dates']}", muted=True, size=9.5)
            if sub:
                _run(document.add_paragraph(), sub, muted=True, size=9.5)
            for bullet in bullets:
                document.add_paragraph(bullet, style="List Bullet")


def _cv_section_docx(key: str, content: dict, document, headings: dict, tabular: bool) -> None:
    if key == "summary" and content.get("summary"):
        _docx_heading(document, headings["profile"])
        document.add_paragraph(content["summary"])
    elif key == "experience" and content.get("experience"):
        _docx_heading(document, headings["experience"])
        _docx_entries(document, content["experience"], tabular, kind="experience")
    elif key == "education" and content.get("education"):
        _docx_heading(document, headings["education"])
        _docx_entries(document, content["education"], tabular, kind="education")
    elif key == "skills" and content.get("skills"):
        _docx_heading(document, headings["skills"])
        document.add_paragraph(", ".join(content["skills"]))
    elif key == "certifications" and content.get("certifications"):
        _docx_heading(document, headings["certifications"])
        for item in content["certifications"]:
            document.add_paragraph(item, style="List Bullet")
    elif key == "languages" and content.get("languages"):
        _docx_heading(document, headings["languages"])
        document.add_paragraph(", ".join(content["languages"]))


def cv_docx(content: dict, paper: str) -> bytes:
    document = _docx_base(paper)
    headings = content["headings"]
    tabular = content.get("tabular", False)
    if content.get("format") == "de":
        _run(document.add_paragraph(), content["title"], bold=True, size=13, muted=True)
    _run(document.add_paragraph(), content["name"], bold=True, size=18)
    _run(document.add_paragraph(), "  ·  ".join(content.get("contact", [])), muted=True, size=9)
    if content.get("personal"):
        _docx_heading(document, headings["personal"])
        for label, value in content["personal"]:
            paragraph = document.add_paragraph()
            _run(paragraph, f"{label}: ", muted=True)
            _run(paragraph, value)
    for key in content.get("section_order") or SECTION_KEYS:
        _cv_section_docx(key, content, document, headings, tabular)
    if content.get("place_and_date"):
        document.add_paragraph()
        document.add_paragraph(content["place_and_date"])
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def letter_docx(content: dict, paper: str) -> bytes:
    document = _docx_base(paper)
    _run(document.add_paragraph(), content["name"], bold=True, size=16)
    _run(document.add_paragraph(), "  ·  ".join(content.get("contact", [])), muted=True, size=9)
    document.add_paragraph()
    document.add_paragraph(content["date"])
    document.add_paragraph(content["recipient"])
    _run(document.add_paragraph(), content["subject"], bold=True)
    document.add_paragraph(content["salutation"])
    for paragraph in content["paragraphs"]:
        document.add_paragraph(paragraph)
    document.add_paragraph(content["closing"])
    document.add_paragraph(content["name"])
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()
