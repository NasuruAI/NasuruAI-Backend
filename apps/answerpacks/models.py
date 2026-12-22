"""Answer packs (build plan, Module 3): every field of an application form,
answered from the candidate's confirmed profile.

* :class:`FormSchema` — a job's application form as read from its ATS, one per
  posting version. 200 candidates on one job share one read (US-302).
* :class:`FormField` — one question, classified (M3-3).
* :class:`AnswerPack` — one candidate's answers to one job's form, for one
  version of their profile.
* :class:`Answer` — one field's answer and where it came from.
* :class:`GeneratedDocument` — a CV or cover letter in a country's format, as
  PDF and DOCX (M3-8).
"""

import posixpath

from django.db import models
from django.db.models import Q

from apps.core.models import BaseModel


class FormSchema(BaseModel):
    class Status(models.TextChoices):
        READY = "ready", "Ready"
        UNSUPPORTED = "unsupported", "Needs the browser extension"
        FAILED = "failed", "Could not be read"

    job = models.ForeignKey("jobs.Job", on_delete=models.CASCADE, related_name="form_schemas")
    posting_hash = models.CharField(max_length=64, help_text="The posting version the form was read from.")
    ats = models.CharField(max_length=24, help_text="greenhouse, lever, ashby, …")
    extractor = models.CharField(max_length=40, help_text="Which reader produced it, with its version.")
    status = models.CharField(max_length=12, choices=Status.choices)
    source_url = models.URLField(max_length=1000, blank=True)
    note = models.CharField(
        max_length=300, blank=True, help_text="Shown to the candidate when the form is partial."
    )
    error = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ("-created_at",)
        constraints = [
            # The single-flight backstop (job-queue.md §5): one read per posting version.
            models.UniqueConstraint(fields=["job", "posting_hash"], name="one_schema_per_posting"),
        ]

    def __str__(self) -> str:
        return f"{self.ats} form for {self.job_id} ({self.status})"


class FormField(models.Model):
    class Type(models.TextChoices):
        TEXT = "text", "Short text"
        TEXTAREA = "textarea", "Long text"
        SELECT = "select", "Choose one"
        MULTI_SELECT = "multi_select", "Choose several"
        BOOLEAN = "boolean", "Yes or no"
        FILE = "file", "File upload"
        EMAIL = "email", "Email"
        PHONE = "phone", "Phone"
        URL = "url", "Web address"
        DATE = "date", "Date"
        NUMBER = "number", "Number"

    class Category(models.TextChoices):
        PERSONAL = "personal", "Personal details"
        CONTACT = "contact", "Contact"
        WORK_HISTORY = "work_history", "Work history"
        EDUCATION = "education", "Education"
        SKILLS = "skills", "Skills"
        ELIGIBILITY = "eligibility", "Yes/no eligibility"
        SALARY = "salary", "Salary"
        NOTICE = "notice", "Notice period and start date"
        SPONSORSHIP = "sponsorship", "Visa sponsorship and right to work"
        CRIMINAL = "criminal", "Criminal record"
        EQUAL_OPPORTUNITIES = "equal_opportunities", "Equal opportunities"
        FREE_TEXT = "free_text", "Written answer"
        FILE_UPLOAD = "file_upload", "File upload"
        OTHER = "other", "Other"

    #: Never pre-filled: the candidate answers these themselves (M3-6).
    SENSITIVE = {
        Category.SALARY,
        Category.NOTICE,
        Category.SPONSORSHIP,
        Category.CRIMINAL,
        Category.EQUAL_OPPORTUNITIES,
    }

    schema = models.ForeignKey(FormSchema, on_delete=models.CASCADE, related_name="fields")
    key = models.CharField(max_length=200, help_text="The ATS's own field name.")
    label = models.CharField(max_length=1000)
    help_text = models.TextField(blank=True)
    field_type = models.CharField(max_length=14, choices=Type.choices)
    options = models.JSONField(default=list, blank=True, help_text="[{'label': …, 'value': …}]")
    required = models.BooleanField(default=False)
    max_length = models.PositiveIntegerField(null=True, blank=True)
    category = models.CharField(max_length=20, choices=Category.choices)
    section = models.CharField(max_length=40, blank=True, help_text="e.g. Application, Equal opportunities")
    order = models.PositiveSmallIntegerField()

    class Meta:
        ordering = ("schema", "order")
        constraints = [models.UniqueConstraint(fields=["schema", "key"], name="one_field_per_key")]

    def __str__(self) -> str:
        return f"{self.label[:60]} ({self.category})"

    @property
    def is_sensitive(self) -> bool:
        return self.category in self.SENSITIVE


class AnswerPack(BaseModel):
    class Status(models.TextChoices):
        QUEUED = "queued", "Queued"
        READING_FORM = "reading_form", "Reading the form"
        ANSWERING = "answering", "Writing answers"
        READY = "ready", "Ready"
        FAILED = "failed", "Failed"

    candidate = models.ForeignKey(
        "candidates.Candidate", on_delete=models.CASCADE, related_name="answer_packs"
    )
    job = models.ForeignKey("jobs.Job", on_delete=models.CASCADE, related_name="answer_packs")
    form_schema = models.ForeignKey(
        FormSchema, null=True, blank=True, on_delete=models.SET_NULL, related_name="packs"
    )
    profile_version = models.PositiveIntegerField(help_text="The profile the answers were written from.")
    status = models.CharField(max_length=14, choices=Status.choices, default=Status.QUEUED)
    task_id = models.UUIDField(null=True, blank=True)
    error = models.CharField(max_length=300, blank=True)
    error_code = models.CharField(max_length=40, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at",)
        constraints = [
            # One live pack per candidate, job and profile version: asking again
            # returns the same pack; changing the profile makes a new one.
            models.UniqueConstraint(
                fields=["candidate", "job", "profile_version"],
                condition=~Q(status="failed"),
                name="one_pack_per_inputs",
            ),
        ]

    def __str__(self) -> str:
        return f"Pack {self.pk} ({self.status})"


class Answer(BaseModel):
    class Kind(models.TextChoices):
        FILLED = "filled", "From your profile"
        WRITTEN = "written", "Written from your profile"
        YOU_ANSWER = "you_answer", "You answer"
        UPLOAD = "upload", "Upload a file"
        MISSING = "missing", "Not in your profile"

    pack = models.ForeignKey(AnswerPack, on_delete=models.CASCADE, related_name="answers")
    field = models.ForeignKey(FormField, on_delete=models.CASCADE, related_name="+")
    kind = models.CharField(max_length=10, choices=Kind.choices)
    value = models.TextField(blank=True)
    source = models.CharField(max_length=300, blank=True, help_text='e.g. "Profile: work 2021–2026"')
    fact_ids = models.JSONField(default=list, blank=True)
    guidance = models.TextField(blank=True)
    flagged = models.BooleanField(
        default=False,
        help_text="Our draft couldn't be fully verified (it stays with the draft, not your edit).",
    )
    edited = models.BooleanField(default=False, help_text="The candidate changed it.")
    claims = models.JSONField(
        default=list,
        blank=True,
        help_text='A written answer\'s sentences, each with the fact ids it rests on ("job" for the posting).',
    )
    draft = models.TextField(blank=True, help_text="Our latest written text, kept when the candidate edits.")
    previous = models.TextField(blank=True, help_text="The text before the last Regenerate, to compare.")
    task_id = models.UUIDField(null=True, blank=True, help_text="A Regenerate in progress.")
    regenerations = models.PositiveSmallIntegerField(default=0)

    #: Each written answer can be rewritten this many times (each is a model call).
    MAX_REGENERATIONS = 3

    class Meta:
        constraints = [models.UniqueConstraint(fields=["pack", "field"], name="one_answer_per_field")]

    def __str__(self) -> str:
        return f"{self.field_id}: {self.kind}"


def generated_path(instance, filename: str) -> str:
    """Under the candidate's own prefix; nothing personal in the key."""
    extension = filename.rsplit(".", 1)[-1] if filename.rsplit(".", 1)[-1] in ("pdf", "docx") else "bin"
    return posixpath.join("candidates", str(instance.candidate_id), "generated", f"{instance.pk}.{extension}")


class GeneratedDocument(BaseModel):
    class Kind(models.TextChoices):
        CV = "cv", "CV"
        COVER_LETTER = "cover_letter", "Cover letter"
        #: A statement of purpose / personal statement / Motivationsschreiben,
        #: written for one study programme in its country's convention.
        STATEMENT = "statement", "Statement of purpose"

    class Status(models.TextChoices):
        QUEUED = "queued", "Being written"
        READY = "ready", "Ready"
        FAILED = "failed", "Failed"

    #: A CV bullet can be tightened this many times (each is a model call);
    #: kept here so the API and the editor agree on the cap (web.md §9).
    MAX_TIGHTEN = 3

    candidate = models.ForeignKey(
        "candidates.Candidate", on_delete=models.CASCADE, related_name="generated_documents"
    )
    job = models.ForeignKey("jobs.Job", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    programme = models.ForeignKey(
        "schools.Programme",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="The study programme a statement of purpose is written for.",
    )
    kind = models.CharField(max_length=14, choices=Kind.choices)
    country = models.CharField(max_length=2, help_text="Whose format: DE Lebenslauf, UK CV, US résumé…")
    include_personal_details = models.BooleanField(
        default=False, help_text="Date of birth and nationality, only where that country's CVs expect them."
    )
    in_local_language = models.BooleanField(
        default=False,
        help_text="Body written in the destination's language (German, Dutch), not English.",
    )
    profile_version = models.PositiveIntegerField()
    status = models.CharField(max_length=8, choices=Status.choices, default=Status.QUEUED)
    content = models.JSONField(default=dict, blank=True, help_text="What was rendered, section by section.")
    pdf = models.FileField(upload_to=generated_path, max_length=300, blank=True)
    docx = models.FileField(upload_to=generated_path, max_length=300, blank=True)
    pages = models.PositiveSmallIntegerField(null=True, blank=True)
    over_length = models.BooleanField(default=False, help_text="Longer than this format's usual page count.")
    flagged = models.BooleanField(default=False, help_text="Written text we couldn't fully verify.")
    guidance = models.TextField(blank=True)
    task_id = models.UUIDField(null=True, blank=True)
    error = models.CharField(max_length=300, blank=True)
    error_code = models.CharField(max_length=40, blank=True)

    class Meta:
        ordering = ("-created_at",)
        constraints = [
            models.UniqueConstraint(
                fields=[
                    "candidate",
                    "job",
                    "programme",
                    "kind",
                    "country",
                    "include_personal_details",
                    "in_local_language",
                    "profile_version",
                ],
                condition=~Q(status="failed"),
                nulls_distinct=False,
                name="one_document_per_inputs",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.get_kind_display()} ({self.country}, {self.status})"


# ---------------------------------------------------------------------------
# The browser extension (M3-9)
# ---------------------------------------------------------------------------

#: What an extension token may do. Nothing else: no documents, no payments.
#: ``tracking:write`` only adds and moves the candidate's own board cards.
EXTENSION_SCOPES = ("answerpacks:read", "forms:extract", "tracking:write")


class ExtensionPairing(BaseModel):
    """A 6-digit code shown in Settings → Extension, valid for 5 minutes, once.
    Only its hash is stored."""

    user = models.ForeignKey("accounts.User", on_delete=models.CASCADE, related_name="+")
    code_hash = models.CharField(max_length=64, db_index=True)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)

    def __str__(self) -> str:
        return f"Pairing for {self.user_id}"


class ExtensionToken(BaseModel):
    """A paired browser. The token itself is shown once, at pairing; only its
    hash is stored, with a short prefix to tell devices apart."""

    user = models.ForeignKey("accounts.User", on_delete=models.CASCADE, related_name="extension_tokens")
    token_hash = models.CharField(max_length=64, unique=True)
    prefix = models.CharField(max_length=8)
    device_label = models.CharField(max_length=80, blank=True)
    scopes = models.JSONField(default=list)
    last_used_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at",)

    def __str__(self) -> str:
        return f"Extension {self.prefix}… for {self.user_id}"

    @property
    def is_active(self) -> bool:
        from django.utils import timezone

        return self.revoked_at is None and self.expires_at > timezone.now()


class PageAnswers(BaseModel):
    """Written answers for an application page Nasuru doesn't list (any site),
    asked for from the extension. The job text comes from the page itself and
    the employer hasn't been through our checks, which the extension says.

    One per candidate, page and profile version: asking again for the same page
    returns the same answers, and is charged once (one answer pack).
    """

    class Status(models.TextChoices):
        QUEUED = "queued", "Being written"
        READY = "ready", "Ready"
        FAILED = "failed", "Failed"

    candidate = models.ForeignKey("candidates.Candidate", on_delete=models.CASCADE, related_name="+")
    page_key = models.CharField(max_length=300, help_text="Host and path, normalised.")
    url = models.URLField(max_length=2000)
    page_title = models.CharField(max_length=300, blank=True)
    job_text = models.TextField(blank=True, help_text="The posting as shown on the page, capped.")
    questions = models.JSONField(default=list, help_text="[{'key', 'label', 'max_length'}]")
    profile_version = models.PositiveIntegerField(default=0)
    status = models.CharField(max_length=8, choices=Status.choices, default=Status.QUEUED)
    answers = models.JSONField(
        default=list, blank=True, help_text="[{'key', 'kind', 'value', 'source', 'guidance', 'flagged'}]"
    )
    task_id = models.UUIDField(null=True, blank=True)
    error = models.CharField(max_length=300, blank=True)
    error_code = models.CharField(max_length=40, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at",)
        constraints = [
            models.UniqueConstraint(
                fields=["candidate", "page_key", "profile_version"],
                condition=~Q(status="failed"),
                name="one_live_page_answers_per_profile",
            )
        ]

    def __str__(self) -> str:
        return f"Page answers {self.page_key} ({self.status})"
