"""Reading a CV or certificate into facts the candidate will confirm.

The model proposes; the candidate decides (principles D2, H1). So the prompt
asks for what the document *says*, never what it implies, and every item
carries the page and a verbatim excerpt the candidate can check it against.
"""

from __future__ import annotations

import base64

from apps.core import llm

from .models import CandidateDocument
from .schemas import ExtractedProfile

PURPOSE = "candidates.extract_document"

SYSTEM_PROMPT = """You read CVs, degree certificates, transcripts and language-test results for Nasuru AI, a service that helps African professionals and students apply for jobs and study abroad through legal routes.

Your output becomes a list of facts the candidate will confirm one by one before anything is used. So:

- Extract only what the document states. Never infer, estimate, round, translate or improve anything.
- Copy titles, employer names, qualifications and grades exactly as written. A Nigerian degree class stays as written ("Second Class Upper", "2:1", "4.21/5.00"); do not convert it.
- Dates: use YYYY-MM when the month is given, YYYY when only the year is. If a role says "Present" or "to date", set current to true and leave end null. If a date is missing, leave it null rather than guessing.
- country: a two-letter ISO code only when the document names the country or a city that clearly identifies it (Lagos → NG). Otherwise null.
- For each item, give the 1-based page it appears on and a short verbatim excerpt (under 200 characters) that supports it.
- Education level: secondary for WAEC/NECO/SSCE and equivalents; vocational for trade certificates; diploma for OND/HND/diplomas; bachelor, master, doctorate for degrees; other when unclear.
- Test names: IELTS (IELTS_UKVI when the document says UKVI), TOEFL, PTE, DUOLINGO, CELPIP, TEF, TCF, GOETHE, TELC, TESTDAF, else OTHER.
- skills: short skill names listed in the document, at most 40, no duplicates.
- If the document is not a CV, certificate, transcript or test result, or you cannot read it, return empty lists."""


def _content_block(document: CandidateDocument, content: bytes) -> dict:
    data = base64.standard_b64encode(content).decode("ascii")
    if document.content_type == "application/pdf":
        return {
            "type": "document",
            "source": {"type": "base64", "media_type": "application/pdf", "data": data},
        }
    return {"type": "image", "source": {"type": "base64", "media_type": document.content_type, "data": data}}


def extract(document: CandidateDocument, content: bytes) -> ExtractedProfile:
    """``content`` is the decrypted file, read (and logged) by the caller."""
    instruction = (
        f"This is the candidate's {document.get_kind_display().lower()}. Extract the facts it states."
    )
    messages = [
        {
            "role": "user",
            "content": [_content_block(document, content), {"type": "text", "text": instruction}],
        }
    ]
    return llm.structured(
        ExtractedProfile,
        tier="extract",
        purpose=PURPOSE,
        system=SYSTEM_PROMPT,
        prompt=messages,
        max_tokens=8000,
        subject=f"candidate:{document.candidate_id}",
    )
