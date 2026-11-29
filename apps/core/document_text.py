"""Pull the text layer out of an uploaded document in code, before any model call.

Sending the whole file to the model is what the old extraction did, and a PDF or
image costs far more tokens than its text (a page as an image is ~1-2k tokens; the
same page as text is a few hundred). So we read the text here, with pypdf, and send
only that.

A PDF exported from Word, LibreOffice or a typed statement has a real text layer and
reads cleanly. A *scanned* PDF or a phone photo has no text layer: this returns no
usable text for those, and the caller stops rather than paying to send an image.
OCR for that case is a deliberate later step, not a silent fall back to vision.

This module is pure Python with no Django imports, so it is cheap to unit-test.
"""

from __future__ import annotations

import io
import logging

from pypdf import PdfReader
from pypdf.errors import PyPdfError

logger = logging.getLogger(__name__)

# Below this many characters, treat the document as having no usable text layer
# (a scan often yields a few stray glyphs). The shortest real CV is far above it.
MIN_USABLE_CHARS = 30

# A ceiling so a pathological PDF cannot build a multi-megabyte prompt. ~40k
# characters is already a very long CV; we never need more than this for facts.
MAX_PROMPT_CHARS = 40_000


class DocumentText:
    """Text pulled from a document, one entry per page (1-based when rendered)."""

    def __init__(self, pages: list[str]):
        self.pages = pages

    @property
    def total_chars(self) -> int:
        return sum(len(page) for page in self.pages)

    @property
    def has_text(self) -> bool:
        return self.total_chars >= MIN_USABLE_CHARS

    def as_prompt(self) -> str:
        """The text with a ``[Page N]`` marker before each page.

        The extraction schema asks the model for the 1-based page each fact came
        from; the marker is how it can still answer once we send text, not the file.
        """
        out: list[str] = []
        budget = MAX_PROMPT_CHARS
        for number, text in enumerate(self.pages, start=1):
            if budget <= 0:
                break
            chunk = text[:budget]
            budget -= len(chunk)
            out.append(f"[Page {number}]\n{chunk}".rstrip())
        return "\n\n".join(out)


def extract_pdf_text(content: bytes) -> DocumentText:
    try:
        reader = PdfReader(io.BytesIO(content))
    except (PyPdfError, ValueError, OSError) as exc:
        logger.warning("Could not open PDF for text extraction: %s", exc)
        return DocumentText([])

    pages: list[str] = []
    for page in reader.pages:
        try:
            pages.append((page.extract_text() or "").strip())
        except Exception:  # pypdf can throw on one malformed page; skip just that page
            logger.warning("Could not read text from a PDF page", exc_info=True)
            pages.append("")
    return DocumentText(pages)


def extract_text(content: bytes, content_type: str) -> DocumentText:
    """Best-effort text for a stored document. Empty when there is no text layer."""
    if content_type == "application/pdf":
        return extract_pdf_text(content)
    # Images (image/jpeg, image/png) carry no text layer. OCR is a later step.
    return DocumentText([])
