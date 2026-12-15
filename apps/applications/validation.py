"""Automatic validation of an uploaded document against a per-type standard.

A student can upload anything. Before a document reaches a human reviewer we
check, in code, that it is at least the *kind* of document the checklist item
asked for — a bank statement uploaded for "International passport" is bounced
back to the student with a reason, instead of sitting in the review queue.

The check itself is deterministic and runs on every upload. What it checks
*against* — the words a genuine document of that type contains — is a per-type
:class:`~apps.applications.models.DocumentStandard`, derived **once** (by the
model, from the requirement's own wording, not from a possibly-junk first
upload) and then cached in the database. The model is therefore called at most
once per new document type, never per upload.

Two deliberate safety choices:

* **Fail open to a human.** Anything we cannot read as text (a scan or phone
  photo with no text layer) and any unexpected error pass straight through to
  staff review. A validation bug must never block a legitimate upload.
* **Lenient fallback.** When the model is unavailable we still build a standard
  from the requirement's label, but a lenient one, so a student is never stuck
  behind a weak standard — we only reject what clearly matches nothing.
"""

from __future__ import annotations

import logging
import re

from django.utils.text import slugify
from pydantic import BaseModel, ConfigDict

from apps.core import llm
from apps.core.document_text import MIN_USABLE_CHARS, extract_text

from .models import ChecklistItemInstance, DocumentStandard

logger = logging.getLogger(__name__)

PURPOSE = "applications.document_standard"

# Words too generic to identify a document type on their own — dropped when we
# fall back to building a standard out of the requirement label.
_STOP = {
    "your",
    "their",
    "the",
    "and",
    "for",
    "with",
    "from",
    "copy",
    "copies",
    "scan",
    "scanned",
    "upload",
    "document",
    "documents",
    "file",
    "files",
    "official",
}

DERIVE_SYSTEM = """You define a validation standard for one type of document a student uploads.

Given the document type's name and guidance, list the words and short phrases that the
text of a GENUINE document of this type almost always contains. Follow these rules:
- strong_keywords: words or short phrases so specific that any ONE alone proves the type
  (e.g. "passport no." for a passport). All lowercase. Leave empty if none are that decisive.
- supporting_keywords: 4-10 common words or phrases; several together indicate the type. Lowercase.
- min_supporting: how many of the supporting_keywords must appear to accept the document (2 or 3 is typical).
- reject_hint: one short, friendly sentence telling the student what to upload instead, shown when a file does not match.
Return only the JSON object."""


class StandardSchema(BaseModel):
    model_config = ConfigDict(extra="ignore")
    strong_keywords: list[str] = []
    supporting_keywords: list[str] = []
    min_supporting: int = 2
    reject_hint: str = ""


# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------


def normalize(text: str) -> str:
    """Lowercase and collapse whitespace, so matching is layout-insensitive."""
    return re.sub(r"\s+", " ", (text or "").lower()).strip()


def _clean_keywords(values: list[str]) -> list[str]:
    seen: dict[str, None] = {}
    for value in values or []:
        kw = normalize(value)
        if len(kw) >= 2:
            seen.setdefault(kw, None)
    return list(seen)


def _contains(norm_text: str, keyword: str) -> bool:
    kw = keyword.strip().lower()
    if not kw:
        return False
    return re.search(r"\b" + re.escape(kw) + r"\b", norm_text) is not None


def _readable_text(content: bytes, content_type: str) -> str:
    """Best-effort text of an upload, or '' when there is no text layer to check."""
    extracted = extract_text(content, content_type)
    if extracted.has_text:
        return extracted.as_prompt()
    # Plain-text uploads (and the odd unlabelled file) have no PDF/image path.
    if content_type.startswith("text/") or not content_type:
        decoded = content.decode("utf-8", "ignore")
        if len(decoded.strip()) >= MIN_USABLE_CHARS:
            return decoded
    return ""


# ---------------------------------------------------------------------------
# Standard derivation (model called at most once per type, then cached)
# ---------------------------------------------------------------------------


def type_key(item: ChecklistItemInstance) -> str:
    """The document-type identity a standard is cached under."""
    return (item.shareable_key or slugify(item.label) or "document")[:120]


def _default_hint(label: str) -> str:
    name = label.strip() or "the requested document"
    return f"This file does not look like {name}. Please upload the correct document."


def _tokens(label: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", (label or "").lower()) if len(w) >= 4 and w not in _STOP]


def _fallback_spec(item: ChecklistItemInstance) -> dict:
    return {
        "strong": [],
        "supporting": _tokens(item.label),
        "min_supporting": 1,
        "reject_hint": _default_hint(item.label),
        "source": DocumentStandard.Source.FALLBACK,
    }


def _llm_spec(item: ChecklistItemInstance) -> dict:
    result = llm.structured(
        StandardSchema,
        tier="extract",
        purpose=PURPOSE,
        system=DERIVE_SYSTEM,
        prompt=f"Document type: {item.label}\nGuidance: {item.help_text or '(none)'}\n",
        max_tokens=600,
        subject=type_key(item),
    )
    strong = _clean_keywords(result.strong_keywords)
    supporting = _clean_keywords(result.supporting_keywords)
    if not strong and not supporting:
        # Nothing usable came back; a keyword fallback is better than an empty
        # standard that would accept everything.
        return _fallback_spec(item)
    min_supporting = result.min_supporting if result.min_supporting and result.min_supporting > 0 else 2
    if supporting:
        min_supporting = min(min_supporting, len(supporting))
    return {
        "strong": strong,
        "supporting": supporting,
        "min_supporting": max(1, min_supporting),
        "reject_hint": result.reject_hint.strip() or _default_hint(item.label),
        "source": DocumentStandard.Source.LLM,
    }


def _derive_spec(item: ChecklistItemInstance) -> dict:
    if llm.is_enabled():
        try:
            return _llm_spec(item)
        except llm.LlmError:
            logger.warning("Could not derive a document standard for %r; using keyword fallback.", item.label)
    return _fallback_spec(item)


def standard_for(item: ChecklistItemInstance) -> DocumentStandard:
    """The cached standard for this item's document type, derived once on first use."""
    key = type_key(item)
    existing = DocumentStandard.objects.filter(key=key).first()
    if existing is not None:
        return existing
    spec = _derive_spec(item)
    # get_or_create wraps the insert in a savepoint, so a concurrent first
    # upload of the same new type cannot raise a unique-key error up here.
    standard, _ = DocumentStandard.objects.get_or_create(
        key=key,
        defaults={
            "label": item.label[:200],
            "strong_keywords": spec["strong"],
            "supporting_keywords": spec["supporting"],
            "min_supporting": spec["min_supporting"],
            "reject_hint": spec["reject_hint"],
            "source": spec["source"],
        },
    )
    return standard


# ---------------------------------------------------------------------------
# The check
# ---------------------------------------------------------------------------


def matches_standard(text: str, standard: DocumentStandard) -> bool:
    """True when ``text`` reads like the document type ``standard`` describes."""
    norm = normalize(text)
    strong = [k for k in (standard.strong_keywords or []) if k]
    supporting = [k for k in (standard.supporting_keywords or []) if k]
    if not strong and not supporting:
        return True  # nothing to check against — defer to the human reviewer
    if any(_contains(norm, k) for k in strong):
        return True
    hits = sum(1 for k in supporting if _contains(norm, k))
    return hits >= max(1, standard.min_supporting)


def check_document(item: ChecklistItemInstance, content: bytes, content_type: str) -> tuple[bool, str]:
    """``(ok, reason)`` for an upload. ``ok`` false means auto-reject with ``reason``.

    Fails open: unreadable files (scans/photos) and any unexpected error return
    ``(True, "")`` so the document still reaches a human reviewer.
    """
    try:
        text = _readable_text(content, content_type or "")
        if not text:
            return True, ""  # no text layer — a human looks at it
        standard = standard_for(item)
        if matches_standard(text, standard):
            return True, ""
        return False, standard.reject_hint or _default_hint(item.label)
    except Exception:  # pragma: no cover - a validation bug must never block an upload
        logger.exception(
            "Document validation errored for item %s; passing to review.", getattr(item, "pk", "?")
        )
        return True, ""
