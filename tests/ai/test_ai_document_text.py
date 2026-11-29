"""apps.core.document_text: reading a document's text layer in code."""

import io

from reportlab.pdfgen import canvas

from apps.core import document_text


def _pdf(text: str) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    c.drawString(72, 720, text)
    c.showPage()
    c.save()
    return buf.getvalue()


def test_a_text_pdf_is_read_with_page_markers():
    doc = document_text.extract_text(_pdf("Ada Obi - Python - BSc Statistics"), "application/pdf")
    assert doc.has_text
    prompt = doc.as_prompt()
    assert "[Page 1]" in prompt
    assert "Ada Obi" in prompt


def test_each_page_gets_its_own_marker():
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    c.drawString(72, 720, "First page text here")
    c.showPage()
    c.drawString(72, 720, "Second page text here")
    c.showPage()
    c.save()
    doc = document_text.extract_text(buf.getvalue(), "application/pdf")
    prompt = doc.as_prompt()
    assert "[Page 1]" in prompt and "[Page 2]" in prompt


def test_an_image_has_no_text_layer():
    assert document_text.extract_text(b"\x89PNG\r\n\x1a\n", "image/png").has_text is False


def test_a_corrupt_pdf_is_handled_gracefully():
    assert document_text.extract_text(b"not a pdf at all", "application/pdf").has_text is False


def test_the_prompt_is_capped_so_a_huge_pdf_cannot_blow_up_the_request():
    doc = document_text.DocumentText(["x" * 100_000])
    assert len(doc.as_prompt()) <= document_text.MAX_PROMPT_CHARS + len("[Page 1]\n")
