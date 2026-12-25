"""The candidate profile: the single source of truth (build plan, Module 1).

Every CV, answer and score comes from here, so three rules are enforced by the
schema rather than by care:

* A fact is usable only once the candidate has confirmed it. Extraction creates
  facts as ``unconfirmed``; nothing downstream reads those.
* Every change to what the rules engine can see bumps ``profile_version``. The
  eligibility writer compares versions, so an old result can never overwrite
  a newer one (docs/nasuru-ai/job-queue.md §4.2).
* One active destination per candidate — a unique partial index, not a check
  in a view.
"""

import posixpath
import uuid

from django.conf import settings
from django.contrib.postgres.indexes import GinIndex
from django.db import models
from django.db.models import Q

from apps.core.models import BaseModel
from apps.core.storage import safe_extension

#: The seven destinations Nasuru AI supports.
DESTINATIONS = {
    "DE": "Germany",
    "GB": "United Kingdom",
    "CA": "Canada",
    "IE": "Ireland",
    "NL": "Netherlands",
    "CH": "Switzerland",
    "US": "United States",
}

DESTINATION_CHOICES: list[tuple[str, str]] = sorted(DESTINATIONS.items(), key=lambda item: item[1])

#: Countries of origin with their own grading and document profiles.
ORIGINS = {"NG": "Nigeria", "GH": "Ghana", "KE": "Kenya"}


class Candidate(BaseModel):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="candidate")
    origin_country = models.CharField(max_length=2, default="NG")
    profile_version = models.PositiveIntegerField(
        default=0, help_text="Rises on every change the rules engine can see."
    )
    onboarding_completed_at = models.DateTimeField(null=True, blank=True)

    def __str__(self) -> str:
        return f"Candidate {self.user.identifier}"


def candidate_document_path(instance, filename: str) -> str:
    """``candidates/<candidate-id>/documents/<document-id>.<ext>``.

    The same rules as apps.core.storage: one prefix per person (the unit of
    export and erasure), no personal data in the key, nothing from user input
    but a whitelisted extension.
    """
    return posixpath.join(
        "candidates",
        str(instance.candidate_id),
        "documents",
        f"{instance.pk or uuid.uuid4()}.{safe_extension(filename)}",
    )


class CandidateDocument(BaseModel):
    class Kind(models.TextChoices):
        CV = "cv", "CV"
        DEGREE = "degree_certificate", "Degree certificate"
        TRANSCRIPT = "transcript", "Transcript"
        PASSPORT = "passport_bio", "Passport bio page"
        LANGUAGE_TEST = "language_test", "Language test result"
        BANK_STATEMENT = "bank_statement", "Bank statement"
        TB_CERTIFICATE = "tb_certificate", "TB test certificate"
        POLICE_CERTIFICATE = "police_certificate", "Police certificate"
        OFFER_LETTER = "offer_letter", "Offer letter or CoS"
        VISA = "visa", "Visa or residence permit"
        OTHER = "other", "Other"

    class Status(models.TextChoices):
        UPLOADED = "uploaded", "Uploaded"
        EXTRACTING = "extracting", "Being read"
        EXTRACTED = "extracted", "Read"
        FAILED = "failed", "Could not be read"
        NOT_EXTRACTED = "not_extracted", "Stored only"

    candidate = models.ForeignKey(Candidate, on_delete=models.CASCADE, related_name="documents")
    kind = models.CharField(max_length=24, choices=Kind.choices)
    file = models.FileField(upload_to=candidate_document_path, max_length=300)
    original_filename = models.CharField(max_length=255)
    content_type = models.CharField(max_length=100)
    size_bytes = models.PositiveIntegerField()
    sha256 = models.CharField(max_length=64)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.UPLOADED)
    extraction_task_id = models.UUIDField(null=True, blank=True)
    extraction_error = models.CharField(max_length=300, blank=True)
    facts_extracted = models.PositiveSmallIntegerField(default=0)
    # The vault (M5-1): what it is and when it runs out.
    label = models.CharField(max_length=120, blank=True, help_text='e.g. "Passport (current)"')
    issued_on = models.DateField(null=True, blank=True)
    expires_on = models.DateField(null=True, blank=True, db_index=True)

    class Meta:
        ordering = ("-created_at",)
        constraints = [
            # The same file uploaded twice (a retry on a bad connection) is one
            # document, read once.
            models.UniqueConstraint(
                fields=["candidate", "sha256"], name="one_document_per_file_per_candidate"
            ),
            models.CheckConstraint(
                condition=Q(issued_on__isnull=True)
                | Q(expires_on__isnull=True)
                | Q(expires_on__gt=models.F("issued_on")),
                name="document_expires_after_issue",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.get_kind_display()}: {self.original_filename}"


class CandidateKey(models.Model):
    """The candidate's data key, wrapped by the master key (apps.candidates.vault)."""

    candidate = models.OneToOneField(Candidate, on_delete=models.CASCADE, related_name="vault_key")
    wrapped_key = models.BinaryField()
    master_key_id = models.CharField(max_length=40)
    created_at = models.DateTimeField(auto_now_add=True)
    shredded_at = models.DateTimeField(null=True, blank=True)

    def __str__(self) -> str:
        return f"Key for {self.candidate_id}" + (" (shredded)" if self.shredded_at else "")


class DocumentAccess(models.Model):
    """Every time a stored document is opened, downloaded, read by the model or deleted."""

    class Action(models.TextChoices):
        UPLOAD = "upload", "Uploaded"
        VIEW = "view", "Viewed"
        DOWNLOAD = "download", "Downloaded"
        EXTRACT = "extract", "Read by the model"
        CHECK = "check", "Checked"
        SHARE = "share", "Added to an application"
        DELETE = "delete", "Deleted"

    candidate = models.ForeignKey(Candidate, on_delete=models.CASCADE, related_name="document_accesses")
    document_id = models.UUIDField(help_text="Kept after the document itself is deleted.")
    document_kind = models.CharField(max_length=24)
    action = models.CharField(max_length=10, choices=Action.choices)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    actor_label = models.CharField(max_length=60, help_text="you, a Nasuru worker, staff: <name>")
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ("-created_at",)

    def __str__(self) -> str:
        return f"{self.document_kind} {self.action} by {self.actor_label}"


def upload_part_path(instance, filename: str) -> str:
    return posixpath.join(
        "candidates", str(instance.session.candidate_id), "uploads", str(instance.session_id), filename
    )


class UploadSession(BaseModel):
    """A resumable upload: the phone sends the file in chunks and, after a
    dropped connection, asks which chunks arrived and sends the rest."""

    class Status(models.TextChoices):
        OPEN = "open", "Receiving"
        COMPLETE = "complete", "Complete"
        EXPIRED = "expired", "Expired"

    candidate = models.ForeignKey(Candidate, on_delete=models.CASCADE, related_name="upload_sessions")
    kind = models.CharField(max_length=24, choices=CandidateDocument.Kind.choices)
    filename = models.CharField(max_length=255)
    size_bytes = models.PositiveIntegerField()
    sha256 = models.CharField(
        max_length=64, help_text="Of the whole file, from the client; checked on completion."
    )
    chunk_size = models.PositiveIntegerField()
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.OPEN)
    expires_at = models.DateTimeField()
    document = models.ForeignKey(
        CandidateDocument, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    @property
    def total_chunks(self) -> int:
        return max(1, -(-self.size_bytes // self.chunk_size))

    def __str__(self) -> str:
        return f"Upload {self.pk} ({self.status})"


class UploadPart(models.Model):
    session = models.ForeignKey(UploadSession, on_delete=models.CASCADE, related_name="parts")
    index = models.PositiveIntegerField()
    file = models.FileField(upload_to=upload_part_path, max_length=300)
    size_bytes = models.PositiveIntegerField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=["session", "index"], name="one_part_per_index")]

    def __str__(self) -> str:
        return f"Chunk {self.index} of {self.session_id}"


class FundsCheck(BaseModel):
    """Bank statements checked against a destination's maintenance-funds rule (M5-3)."""

    class Status(models.TextChoices):
        CHECKING = "checking", "Checking"
        DONE = "done", "Done"
        FAILED = "failed", "Could not be checked"

    candidate = models.ForeignKey(Candidate, on_delete=models.CASCADE, related_name="funds_checks")
    documents = models.ManyToManyField(CandidateDocument, related_name="funds_checks")
    route = models.ForeignKey(
        "rules.Route", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.CHECKING)
    extracted = models.JSONField(
        default=list, blank=True, help_text="Per statement: holder, currency, dated balances."
    )
    results = models.JSONField(default=dict, blank=True)
    task_id = models.UUIDField(null=True, blank=True)
    error = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ("-created_at",)

    def __str__(self) -> str:
        return f"Funds check {self.pk} ({self.status})"


class ProfileFact(BaseModel):
    class Kind(models.TextChoices):
        WORK = "work", "Work experience"
        EDUCATION = "education", "Education"
        CERTIFICATION = "certification", "Certification"
        TEST_SCORE = "test_score", "Test score"
        LANGUAGE = "language", "Language"
        SKILL = "skill", "Skill"

    class Status(models.TextChoices):
        UNCONFIRMED = "unconfirmed", "Please confirm"
        CONFIRMED = "confirmed", "Confirmed"
        REJECTED = "rejected", "Rejected"

    class Origin(models.TextChoices):
        EXTRACTED = "extracted", "Read from a document"
        ENTERED = "entered", "Entered by the candidate"

    candidate = models.ForeignKey(Candidate, on_delete=models.CASCADE, related_name="facts")
    kind = models.CharField(max_length=16, choices=Kind.choices)
    data = models.JSONField(help_text="Validated against apps.candidates.schemas for the kind.")
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.UNCONFIRMED)
    origin = models.CharField(max_length=10, choices=Origin.choices)
    source_document = models.ForeignKey(
        CandidateDocument, null=True, blank=True, on_delete=models.SET_NULL, related_name="facts"
    )
    source_page = models.PositiveSmallIntegerField(null=True, blank=True)
    source_excerpt = models.TextField(blank=True)
    version = models.PositiveIntegerField(default=1, help_text="Compare-and-set on every change.")
    viewed_at = models.DateTimeField(null=True, blank=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("kind", "created_at")
        indexes = [models.Index(fields=["candidate", "status", "kind"])]
        constraints = [
            models.CheckConstraint(
                condition=~Q(status="confirmed") | Q(confirmed_at__isnull=False),
                name="confirmed_fact_has_timestamp",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.kind} ({self.status})"


class Questionnaire(BaseModel):
    """Answers the CV can't give (build plan, intake step 4). Entered by the
    candidate, so they count as confirmed by definition."""

    class MaritalStatus(models.TextChoices):
        SINGLE = "single", "Single"
        MARRIED = "married", "Married"
        PARTNERED = "partnered", "In a civil partnership"
        DIVORCED = "divorced", "Divorced"
        WIDOWED = "widowed", "Widowed"

    class SavingsBand(models.TextChoices):
        UNDER_1M = "under_1m", "Under ₦1m"
        M1_5 = "1m_5m", "₦1m–₦5m"
        M5_15 = "5m_15m", "₦5m–₦15m"
        M15_40 = "15m_40m", "₦15m–₦40m"
        OVER_40M = "over_40m", "Over ₦40m"

    candidate = models.OneToOneField(Candidate, on_delete=models.CASCADE, related_name="questionnaire")
    nationality = models.CharField(max_length=2, blank=True)
    second_nationality = models.CharField(max_length=2, blank=True)
    date_of_birth = models.DateField(null=True, blank=True)
    marital_status = models.CharField(max_length=12, choices=MaritalStatus.choices, blank=True)
    dependants = models.PositiveSmallIntegerField(null=True, blank=True)
    partner_accompanying = models.BooleanField(null=True, blank=True)
    savings_band = models.CharField(max_length=12, choices=SavingsBand.choices, blank=True)
    previous_refusals = models.BooleanField(null=True, blank=True)
    refusals = models.JSONField(
        default=list,
        blank=True,
        help_text="[{country, year, visa_type}] — declared, explained, never hidden.",
    )
    history_gaps = models.TextField(blank=True)
    open_to_study = models.BooleanField(null=True, blank=True)
    open_to_retrain = models.BooleanField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    def __str__(self) -> str:
        return f"Questionnaire for {self.candidate_id}"


class DestinationChoice(BaseModel):
    candidate = models.ForeignKey(Candidate, on_delete=models.CASCADE, related_name="destinations")
    country = models.CharField(max_length=2, choices=DESTINATION_CHOICES)
    active = models.BooleanField(default=True)
    chosen_at = models.DateTimeField()
    archived_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-chosen_at",)
        constraints = [
            # Build plan: "The one-country rule sits in the database, not only the UI."
            models.UniqueConstraint(
                fields=["candidate"], condition=Q(active=True), name="one_active_destination"
            ),
            # Switching back to a country restores its pipeline: one row per country.
            models.UniqueConstraint(fields=["candidate", "country"], name="one_choice_row_per_country"),
        ]

    def __str__(self) -> str:
        return f"{self.candidate_id} → {self.country}{' (active)' if self.active else ''}"


class OccupationCode(models.Model):
    """An entry in an official occupation classification, imported from the
    publisher's file (``make import-occupations``). Never hand-typed."""

    class System(models.TextChoices):
        ISCO08 = "isco08", "ISCO-08"
        SOC2020 = "soc2020", "UK SOC 2020"
        NOC2021 = "noc2021", "Canada NOC 2021"
        KLDB2010 = "kldb2010", "Germany KldB 2010"
        ONET = "onet", "US O*NET-SOC"

    system = models.CharField(max_length=10, choices=System.choices)
    code = models.CharField(max_length=20)
    title = models.CharField(max_length=300)
    teer = models.PositiveSmallIntegerField(
        null=True, blank=True, help_text="Canada NOC TEER category (0–5)."
    )
    source = models.ForeignKey(
        "sources.Source", null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )

    class Meta:
        ordering = ("system", "code")
        constraints = [
            models.UniqueConstraint(fields=["system", "code"], name="one_occupation_code_per_system")
        ]
        # Fuzzy title search for the occupation combobox and CV suggestions.
        indexes = [GinIndex(fields=["title"], name="occupation_title_trgm", opclasses=["gin_trgm_ops"])]

    def __str__(self) -> str:
        return f"{self.get_system_display()} {self.code} {self.title}"


class OccupationCrosswalk(models.Model):
    """Official correspondence between two classifications, imported."""

    from_system = models.CharField(max_length=10, choices=OccupationCode.System.choices)
    from_code = models.CharField(max_length=20)
    to_system = models.CharField(max_length=10, choices=OccupationCode.System.choices)
    to_code = models.CharField(max_length=20)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["from_system", "from_code", "to_system", "to_code"], name="one_crosswalk_row"
            )
        ]
        indexes = [models.Index(fields=["from_system", "from_code"])]

    def __str__(self) -> str:
        return f"{self.from_system} {self.from_code} → {self.to_system} {self.to_code}"


class CandidateOccupation(BaseModel):
    candidate = models.ForeignKey(Candidate, on_delete=models.CASCADE, related_name="occupations")
    system = models.CharField(max_length=10, choices=OccupationCode.System.choices)
    code = models.CharField(max_length=20)
    title = models.CharField(max_length=300)
    mapped = models.JSONField(default=dict, help_text="{system: [codes]} from the crosswalks.")
    is_primary = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["candidate"], condition=Q(is_primary=True), name="one_primary_occupation"
            )
        ]

    def __str__(self) -> str:
        return f"{self.system} {self.code}"


def export_path(instance, filename: str) -> str:
    return posixpath.join("candidates", str(instance.candidate_id), "exports", f"{instance.pk}.zip")


class DataExport(BaseModel):
    """Everything we hold about a candidate, as a zip (D5). Encrypted like
    every other candidate file; downloadable for 7 days."""

    class Status(models.TextChoices):
        BUILDING = "building", "Building"
        READY = "ready", "Ready"
        FAILED = "failed", "Failed"
        EXPIRED = "expired", "Expired"

    candidate = models.ForeignKey(Candidate, on_delete=models.CASCADE, related_name="exports")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.BUILDING)
    file = models.FileField(upload_to=export_path, max_length=300, blank=True)
    size_bytes = models.PositiveBigIntegerField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    task_id = models.UUIDField(null=True, blank=True)
    error = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ("-created_at",)

    def __str__(self) -> str:
        return f"Export {self.pk} ({self.status})"


class ErasureRecord(models.Model):
    """What remains after an erasure: that it happened, and when. No personal data."""

    candidate_ref = models.UUIDField(help_text="The erased candidate's id, for support and audits only.")
    requested_at = models.DateTimeField()
    key_shredded_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    files_deleted = models.PositiveIntegerField(default=0)

    def __str__(self) -> str:
        return f"Erasure of {self.candidate_ref}"


#: The sections a public profile shows unless the candidate changes them. Test
#: scores are left out by default: they are often only for a visa file.
PUBLIC_PROFILE_SECTIONS = ["work", "education", "certification", "skill", "language"]


def public_profile_sections() -> list[str]:
    return list(PUBLIC_PROFILE_SECTIONS)


class PublicProfile(BaseModel):
    """A shareable page of the candidate's confirmed profile: a portfolio, and
    a resume when printed. Off until they turn it on; the link has a random
    part, so it can't be guessed, and can be replaced to cut off old copies.
    Email and phone are hidden unless they choose to show them."""

    candidate = models.OneToOneField(Candidate, on_delete=models.CASCADE, related_name="public_profile")
    slug = models.SlugField(max_length=64, unique=True)
    enabled = models.BooleanField(default=False)
    headline = models.CharField(max_length=140, blank=True)
    about = models.TextField(max_length=1200, blank=True)
    show_email = models.BooleanField(default=False)
    show_phone = models.BooleanField(default=False)
    sections = models.JSONField(default=public_profile_sections)
    view_count = models.PositiveIntegerField(default=0)
    last_viewed_at = models.DateTimeField(null=True, blank=True)

    def __str__(self) -> str:
        return f"Public profile {self.slug}{'' if self.enabled else ' (off)'}"
