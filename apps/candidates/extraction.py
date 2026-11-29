"""Reading a CV or certificate into facts the candidate will confirm.

The model proposes; the candidate decides (principles D2, H1). So the prompt
asks for what the document *says*, never what it implies, and every item
carries the page and a verbatim excerpt the candidate can check it against.

The document's text is pulled out in code first (``document_text``) and only the
text is sent to the model — never the file. Text costs a fraction of the tokens a
PDF or image does, and the model never needs to see the original to list facts
from it. A file with no text layer (a scan or a photo) is not sent at all: it
raises :class:`UnreadableDocument`, and the candidate is asked to type the details.
"""

from __future__ import annotations

from apps.core import document_text, llm
from apps.core.llm import LlmPermanentError

from .models import CandidateDocument
from .schemas import ExtractedProfile

PURPOSE = "candidates.extract_document"


class UnreadableDocument(LlmPermanentError):
    """No text could be read from the document (e.g. a scan or photo).

    A subclass of :class:`LlmPermanentError` so retrying does not help and the
    job queue dead-letters it like any other permanent failure; the handler
    catches it first to show a friendlier, non-technical message.
    """

    code = "unreadable_document"


SYSTEM_PROMPT = """You read CVs, degree certificates, transcripts and language-test results for Nasuru AI, a service that helps African professionals and students apply for jobs and study abroad through legal routes.

You are given the document's text, with each page prefixed by a "[Page N]" marker.

Your output becomes a list of facts the candidate will confirm one by one before anything is used. So:

- Extract only what the document states. Never infer, estimate, round, translate or improve anything.
- Copy titles, employer names, qualifications and grades exactly as written. A Nigerian degree class stays as written ("Second Class Upper", "2:1", "4.21/5.00"); do not convert it.
- Dates: use YYYY-MM when the month is given, YYYY when only the year is. If a role says "Present" or "to date", set current to true and leave end null. If a date is missing, leave it null rather than guessing.
- country: a two-letter ISO code only when the document names the country or a city that clearly identifies it (Lagos → NG). Otherwise null.
- For each item, give the 1-based page it appears on (from the "[Page N]" marker above the text it came from) and a short verbatim excerpt (under 200 characters) that supports it.
- Education level: secondary for WAEC/NECO/SSCE and equivalents; vocational for trade certificates; diploma for OND/HND/diplomas; bachelor, master, doctorate for degrees; other when unclear.
- Test names: IELTS (IELTS_UKVI when the document says UKVI), TOEFL, PTE, DUOLINGO, CELPIP, TEF, TCF, GOETHE, TELC, TESTDAF, else OTHER.
- skills: short skill names listed in the document, at most 40, no duplicates.
- If the document is not a CV, certificate, transcript or test result, or you cannot read it, return empty lists."""


def extract(document: CandidateDocument, content: bytes) -> ExtractedProfile:
    """``content`` is the decrypted file, read (and logged) by the caller."""
    text = document_text.extract_text(content, document.content_type)
    if not text.has_text:
        raise UnreadableDocument(
            f"No text layer in {document.original_filename!r} ({document.content_type})."
        )

    instruction = (
        f"This is the candidate's {document.get_kind_display().lower()}, given as text. "
        f"Extract the facts it states.\n\n{text.as_prompt()}"
    )
    return llm.structured(
        ExtractedProfile,
        tier="extract",
        purpose=PURPOSE,
        system=SYSTEM_PROMPT,
        prompt=instruction,
        max_tokens=8000,
        subject=f"candidate:{document.candidate_id}",
    )
