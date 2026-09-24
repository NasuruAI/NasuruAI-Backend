"""Reading a job's application form from its ATS (M3-1, Path A).

* **Greenhouse** publishes every question of a posting, with types, options
  and the equal-opportunities section: read in full.
* **Lever** and **Ashby** publish postings but not their questions. We use
  their standard application fields and say so; custom questions are read by
  the browser extension on the page itself (Path B, B17).
* Anything else (no public ATS board): unsupported here, and the candidate is
  pointed to the extension.

This module fetches and describes; it never submits anything.
"""

from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass, field

from apps.ingestion import http

from . import classify
from .models import FormField, FormSchema

T = FormField.Type
ATS_WITH_BOARDS = ("greenhouse", "lever", "ashby")
EXTENSION_NOTE = "Some questions on this form are only visible on the application page. Open it with the Nasuru extension to answer them."


@dataclass
class Field:
    key: str
    label: str
    field_type: str
    required: bool = False
    options: list = field(default_factory=list)
    help_text: str = ""
    max_length: int | None = None
    section: str = "Application"

    def classified(self, order: int) -> dict:
        category = classify.classify(self.label, self.key, self.field_type)
        data = asdict(self)
        data.update(category=category, order=order, section=classify.section_for(category, self.section))
        return data


@dataclass
class ReadForm:
    status: str
    ats: str
    extractor: str
    fields: list[dict] = field(default_factory=list)
    source_url: str = ""
    note: str = ""
    error: str = ""


def ats_posting(job):
    """The posting on an employer's own ATS board, if the job has one."""
    source = (
        job.sources.select_related("posting__feed")
        .filter(posting__feed__provider__in=ATS_WITH_BOARDS)
        .order_by("posting__feed__provider")
        .first()
    )
    return source.posting if source else None


def form_version(job) -> str:
    """Changes when the posting changes, so an edited form is read again."""
    posting = ats_posting(job)
    basis = (
        f"{posting.feed.provider}:{posting.external_id}:{posting.content_hash}"
        if posting
        else f"none:{job.canonical_key}"
    )
    return hashlib.sha256(basis.encode()).hexdigest()


# ---------------------------------------------------------------------------
# Greenhouse
# ---------------------------------------------------------------------------

_GREENHOUSE_TYPES = {
    "input_text": T.TEXT,
    "textarea": T.TEXTAREA,
    "multi_value_single_select": T.SELECT,
    "multi_value_multi_select": T.MULTI_SELECT,
    "input_file": T.FILE,
}
_YES_NO = {"yes", "no"}


def _options(values) -> list[dict]:
    return [
        {"label": str(v.get("label", "")), "value": str(v.get("value", v.get("id", "")))}
        for v in values or []
    ]


def _gh_type(raw_type: str, name: str, options: list[dict]) -> str | None:
    field_type = _GREENHOUSE_TYPES.get(raw_type)
    if field_type is None:
        return None  # input_hidden and anything new: not something a person answers
    if field_type == T.SELECT and {o["label"].strip().lower() for o in options} == _YES_NO:
        return T.BOOLEAN
    if field_type == T.TEXT and name == "email":
        return T.EMAIL
    if field_type == T.TEXT and name == "phone":
        return T.PHONE
    return field_type


def _gh_questions(questions, section: str) -> list[Field]:
    fields = []
    for question in questions or []:
        raw_fields = question.get("fields") or []
        has_file = any(f.get("type") == "input_file" for f in raw_fields)
        for raw in raw_fields:
            name = str(raw.get("name") or "")
            if has_file and raw.get("type") == "textarea":
                continue  # "or paste your CV here": the file is the answer
            options = _options(raw.get("values"))
            field_type = _gh_type(raw.get("type", ""), name, options)
            if field_type is None or not name:
                continue
            fields.append(
                Field(
                    key=name,
                    label=str(question.get("label") or name)[:1000],
                    field_type=field_type,
                    required=bool(question.get("required")),
                    options=options,
                    help_text=str(question.get("description") or "")[:2000],
                    max_length=255 if field_type in (T.TEXT, T.EMAIL, T.PHONE) else None,
                    section=section,
                )
            )
    return fields


def _gh_demographic(block) -> list[Field]:
    fields = []
    for question in (block or {}).get("questions") or []:
        options = [
            {"label": str(o.get("label", "")), "value": str(o.get("id", ""))}
            for o in question.get("answer_options") or []
        ]
        multi = question.get("type") == "multi_value_multi_select"
        fields.append(
            Field(
                key=f"demographic_{question.get('id')}",
                label=str(question.get("label") or "")[:1000],
                field_type=T.MULTI_SELECT if multi else T.SELECT,
                required=bool(question.get("required")),
                options=options,
                section="Equal opportunities",
            )
        )
    return fields


def read_greenhouse(posting) -> ReadForm:
    url = f"https://boards-api.greenhouse.io/v1/boards/{posting.feed.identifier}/jobs/{posting.external_id}"
    body = http.get_json(url, {"questions": "true"})
    fields = _gh_questions(body.get("questions"), "Application")
    fields += _gh_questions(body.get("location_questions"), "Application")
    for block in body.get("compliance") or []:
        fields += _gh_questions(block.get("questions"), "Equal opportunities")
    fields += _gh_demographic(body.get("demographic_questions"))
    seen, unique = set(), []
    for item in fields:
        if item.key not in seen:
            seen.add(item.key)
            unique.append(item)
    return ReadForm(
        status=FormSchema.Status.READY,
        ats="greenhouse",
        extractor="greenhouse-api/1",
        fields=[item.classified(order) for order, item in enumerate(unique)],
        source_url=posting.apply_url or posting.listing_url,
    )


# ---------------------------------------------------------------------------
# Lever and Ashby: their standard application fields
# ---------------------------------------------------------------------------

_STANDARD = {
    "lever": [
        Field("name", "Full name", T.TEXT, True, max_length=255),
        Field("email", "Email", T.EMAIL, True, max_length=255),
        Field("phone", "Phone", T.PHONE, max_length=255),
        Field("org", "Current company", T.TEXT, max_length=255),
        Field("resume", "Resume/CV", T.FILE, True),
        Field("urls[LinkedIn]", "LinkedIn URL", T.URL, max_length=255),
        Field("urls[GitHub]", "GitHub URL", T.URL, max_length=255),
        Field("urls[Portfolio]", "Portfolio URL", T.URL, max_length=255),
        Field("comments", "Additional information: why are you interested in this role?", T.TEXTAREA),
    ],
    "ashby": [
        Field("_systemfield_name", "Name", T.TEXT, True, max_length=255),
        Field("_systemfield_email", "Email", T.EMAIL, True, max_length=255),
        Field("phone", "Phone", T.PHONE, max_length=255),
        Field("_systemfield_resume", "Resume", T.FILE, True),
        Field("linkedin", "LinkedIn profile", T.URL, max_length=255),
    ],
}


def read_standard(posting) -> ReadForm:
    provider = posting.feed.provider
    fields = _STANDARD[provider]
    return ReadForm(
        status=FormSchema.Status.READY,
        ats=provider,
        extractor=f"{provider}-standard/1",
        fields=[item.classified(order) for order, item in enumerate(fields)],
        source_url=posting.apply_url or posting.listing_url,
        note=EXTENSION_NOTE,
    )


def read_form(job) -> ReadForm:
    """Raises :class:`apps.ingestion.http.SourceFailed` when the ATS is having
    a bad moment (the task retries); a closed posting is a ``failed`` form."""
    posting = ats_posting(job)
    if posting is None:
        return ReadForm(
            status=FormSchema.Status.UNSUPPORTED,
            ats="unknown",
            extractor="none",
            source_url=job.apply_url,
            note="We can't read this employer's form from here. Open the application page with the Nasuru extension.",
        )
    try:
        if posting.feed.provider == "greenhouse":
            return read_greenhouse(posting)
        return read_standard(posting)
    except http.NotFound:
        return ReadForm(
            status=FormSchema.Status.FAILED,
            ats=posting.feed.provider,
            extractor="none",
            error="The posting has closed or moved.",
        )
