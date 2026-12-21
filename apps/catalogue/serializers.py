"""Serializers for the catalogue: candidate search results and researcher editing."""

from django.db import transaction
from rest_framework import serializers

from apps.schools.models import Programme

from .models import AgencyHandoff, Intake, Requirement, Scholarship
from .signals import deadline_changed

_SOURCED = ("source", "verified_at", "recheck_after")


class CatalogueRequirementSerializer(serializers.ModelSerializer):
    class Meta:
        model = Requirement
        fields: tuple[str, ...] = ("id", "programme", "kind", "value", "text")


class CatalogueIntakeSerializer(serializers.ModelSerializer):
    class Meta:
        model = Intake
        fields: tuple[str, ...] = (
            "id",
            "programme",
            "starts_on",
            "applications_open",
            "deadline",
            "deadline_note",
        )

    def validate(self, attrs):
        starts = attrs.get("starts_on") or getattr(self.instance, "starts_on", None)
        deadline = attrs.get("deadline", getattr(self.instance, "deadline", None))
        if deadline and starts and deadline > starts:
            raise serializers.ValidationError(
                {"deadline": "The deadline must be on or before the start date."}
            )
        return attrs

    def _announce(self, intake, old):
        if intake.deadline != old:
            transaction.on_commit(
                lambda: deadline_changed.send(
                    sender=Intake, intake_id=intake.pk, old=old, new=intake.deadline
                )
            )

    def create(self, validated_data):
        intake = super().create(validated_data)
        self._announce(intake, None)
        return intake

    def update(self, instance, validated_data):
        old = instance.deadline
        intake = super().update(instance, validated_data)
        self._announce(intake, old)
        return intake


class CatalogueProgrammeSerializer(serializers.ModelSerializer):
    """A researcher's view of one of the agency's programmes: what study search
    shows. The programme itself (name, school, tuition) is the agency's to edit."""

    school = serializers.CharField(source="school.name", read_only=True)
    country = serializers.CharField(source="school.country_code", read_only=True)
    requirements = CatalogueRequirementSerializer(source="entry_requirements", many=True, read_only=True)
    intakes = CatalogueIntakeSerializer(source="study_intakes", many=True, read_only=True)

    class Meta:
        model = Programme
        fields: tuple[str, ...] = (
            "id",
            "school",
            "country",
            "name",
            "study_level",
            "subject",
            "language",
            "duration_months",
            "tuition_amount",
            "tuition_currency",
            "tuition_period",
            "url",
            "post_study_work",
            "pgwp_eligible",
            "shortage_subject",
            "recommended",
            "training_pay",
            "is_active",
            "requirements",
            "intakes",
            *_SOURCED,
        )
        read_only_fields = (
            "name",
            "language",
            "duration_months",
            "tuition_amount",
            "tuition_currency",
            "is_active",
            "verified_at",
            "recheck_after",
        )


class CatalogueScholarshipSerializer(serializers.ModelSerializer):
    class Meta:
        model = Scholarship
        fields: tuple[str, ...] = (
            "id",
            "name",
            "provider",
            "countries",
            "levels",
            "nationalities",
            "excluded_nationalities",
            "institution",
            "value_text",
            "value_amount",
            "value_currency",
            "covers_full_tuition",
            "automatic",
            "awards_count",
            "deadline",
            "return_home_required",
            "return_home_note",
            "url",
            "is_active",
            "featured",
            *_SOURCED,
        )
        read_only_fields = ("verified_at", "recheck_after")


class CataloguePublicScholarshipSerializer(CatalogueScholarshipSerializer):
    source_name = serializers.CharField(source="source.name", read_only=True)
    source_url = serializers.CharField(source="source.url", read_only=True)
    stale = serializers.BooleanField(source="is_stale", read_only=True)

    class Meta(CatalogueScholarshipSerializer.Meta):
        fields: tuple[str, ...] = (
            "id",
            "name",
            "provider",
            "countries",
            "levels",
            "value_text",
            "value_amount",
            "value_currency",
            "covers_full_tuition",
            "automatic",
            "awards_count",
            "deadline",
            "return_home_required",
            "return_home_note",
            "url",
            "featured",
            "source_name",
            "source_url",
            "verified_at",
            "stale",
        )


class ScholarshipEligibilityCheckSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=["nationality", "country", "level", "deadline"])
    outcome = serializers.ChoiceField(choices=["pass", "fail", "unknown"])
    detail = serializers.CharField()


class ScholarshipDetailSerializer(CataloguePublicScholarshipSerializer):
    """A scholarship's own fields plus this candidate's eligibility for it —
    schema-only, see :func:`scholarship_eligibility` / ``ScholarshipDetailView``."""

    status = serializers.ChoiceField(choices=["eligible", "maybe", "not_eligible"])
    checks = ScholarshipEligibilityCheckSerializer(many=True)

    class Meta(CataloguePublicScholarshipSerializer.Meta):
        fields: tuple[str, ...] = (*CataloguePublicScholarshipSerializer.Meta.fields, "status", "checks")


# ---------------------------------------------------------------------------
# Search and detail: declared for the schema only (drf-spectacular's
# `responses=`) — `programme_result()` below still builds the actual dict, so
# these must be kept in step with it. Same pattern as InboxResponseSerializer.
# ---------------------------------------------------------------------------


class InstitutionRefSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    city = serializers.CharField(allow_blank=True)
    country = serializers.CharField()


class ProgrammeSourceSerializer(serializers.Serializer):
    name = serializers.CharField()
    url = serializers.CharField(allow_blank=True)
    verified_at = serializers.DateTimeField()
    stale = serializers.BooleanField()


class ProgrammeFlagsSerializer(serializers.Serializer):
    post_study_work = serializers.BooleanField(allow_null=True)
    pgwp_eligible = serializers.BooleanField(allow_null=True, help_text="Canada only; null elsewhere.")
    licensed_student_sponsor = serializers.BooleanField(allow_null=True, help_text="UK only; null elsewhere.")
    designated_learning_institution = serializers.BooleanField(
        allow_null=True, help_text="Canada only; null elsewhere."
    )
    shortage_subject = serializers.BooleanField()


class NextIntakeSerializer(serializers.Serializer):
    starts_on = serializers.DateField()
    deadline = serializers.DateField(allow_null=True)
    note = serializers.CharField(allow_blank=True)


class ProgrammeScholarshipRefSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    automatic = serializers.BooleanField()


class FxConversionSerializer(serializers.Serializer):
    """A cost line's conversion to naira (``apps.sources.fx.Converted.as_dict``)."""

    amount = serializers.CharField()
    currency = serializers.CharField()
    converted = serializers.CharField()
    quote = serializers.CharField()
    rate = serializers.CharField()
    kind = serializers.CharField(allow_null=True)
    as_of = serializers.DateField()
    source_name = serializers.CharField(allow_null=True)
    source_url = serializers.CharField(allow_null=True)
    is_stale = serializers.BooleanField()


class CostLineSerializer(serializers.Serializer):
    label = serializers.CharField()  # type: ignore[assignment]  # an API field named 'label'
    amount = serializers.CharField()
    currency = serializers.CharField()
    per = serializers.CharField(allow_blank=True)
    total = serializers.CharField()
    ngn = serializers.CharField(allow_null=True, help_text="Null when there's no exchange rate for it.")
    rate = FxConversionSerializer(allow_null=True)
    source_name = serializers.CharField(allow_null=True)
    source_url = serializers.CharField(allow_null=True)
    verified_at = serializers.CharField(allow_null=True)
    stale = serializers.BooleanField()


class ProgrammeCostSerializer(serializers.Serializer):
    """web.md §10.2's CostBreakdown: proof of funds kept apart from the total."""

    lines = CostLineSerializer(many=True)
    proof_of_funds = CostLineSerializer(many=True)
    spend_ngn = serializers.CharField()
    after_scholarships_ngn = serializers.CharField(help_text="After the best automatic award only.")
    automatic_scholarship_ngn = serializers.CharField()
    competitive_scholarships = serializers.ListField(
        child=serializers.DictField(), help_text="{id, name, could_save_ngn} for each one you could win."
    )
    proof_of_funds_ngn = serializers.CharField()
    complete = serializers.BooleanField()
    missing = serializers.ListField(child=serializers.CharField())


class AdmissibilityCheckSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=Requirement.Kind.choices)
    requirement = serializers.CharField()
    outcome = serializers.ChoiceField(choices=["pass", "fail", "unknown"])
    detail = serializers.CharField()


class ProgrammeResultSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    level = serializers.ChoiceField(choices=Programme.StudyLevel.choices)
    subject = serializers.CharField(allow_blank=True)
    language = serializers.CharField()
    duration_months = serializers.IntegerField()
    url = serializers.CharField(allow_blank=True)
    recommended = serializers.BooleanField()
    training_pay = serializers.CharField(allow_blank=True)
    german_level = serializers.CharField(
        allow_blank=True, help_text='The required German level (CEFR), e.g. "B2". Blank if none.'
    )
    institution = InstitutionRefSerializer()
    admissibility = serializers.ChoiceField(choices=["admissible", "maybe", "not_admissible"])
    cost = ProgrammeCostSerializer()
    flags = ProgrammeFlagsSerializer()
    next_intake = NextIntakeSerializer(allow_null=True)
    scholarships = ProgrammeScholarshipRefSerializer(many=True)
    source = ProgrammeSourceSerializer()  # type: ignore[assignment]  # an API field named 'source'


class ProgrammeDetailSerializer(ProgrammeResultSerializer):
    admissibility_checks = AdmissibilityCheckSerializer(many=True)
    intakes = CatalogueIntakeSerializer(many=True)


class GradeToolSerializer(serializers.Serializer):
    """Input for the free public grade converter (web.md §3.3)."""

    grade = serializers.CharField(max_length=120)


class YourGradeSerializer(serializers.Serializer):
    as_written = serializers.CharField(allow_blank=True)
    uk_class = serializers.CharField(allow_null=True)
    uk_class_label = serializers.CharField(allow_null=True)
    german_grade = serializers.CharField(allow_null=True)
    cgpa = serializers.CharField(allow_null=True)
    scale = serializers.CharField(allow_null=True)
    working = serializers.CharField(allow_blank=True)
    indicative = serializers.BooleanField()


class ProgrammeNotShownSerializer(serializers.Serializer):
    not_admissible = serializers.IntegerField()


class ProgrammeSearchResponseSerializer(serializers.Serializer):
    country = serializers.CharField()
    count = serializers.IntegerField()
    page = serializers.IntegerField()
    page_size = serializers.IntegerField()
    results = ProgrammeResultSerializer(many=True)
    not_shown = ProgrammeNotShownSerializer()
    your_grade = YourGradeSerializer(allow_null=True)


#: Shown as the source of a programme the agency entered by hand.
AGENCY_SOURCE = "Nasuru Agency"


def programme_result(programme: Programme, evaluated: dict, *, detail: bool = False) -> dict:
    school = programme.school
    german = next(
        (
            req.value
            for req in programme.entry_requirements.all()
            if req.kind == Requirement.Kind.GERMAN_LEVEL
        ),
        None,
    )
    data = {
        "id": str(programme.pk),
        "name": programme.name,
        "level": programme.study_level,
        "subject": programme.subject,
        "language": programme.language,
        "duration_months": programme.duration_months,
        "url": programme.url,
        "recommended": programme.recommended,
        "training_pay": programme.training_pay,
        "german_level": str(german) if german else "",
        "institution": {
            "id": str(school.pk),
            "name": school.name,
            "city": school.city,
            "country": school.country_code,
        },
        "admissibility": evaluated["admissibility"]["status"],
        "cost": evaluated["cost"],
        "flags": evaluated["flags"],
        "next_intake": evaluated["next_intake"],
        "scholarships": evaluated["scholarships"],
        "source": {
            "name": programme.source.name if programme.source else AGENCY_SOURCE,
            "url": programme.source.url if programme.source else "",
            "verified_at": (programme.verified_at or programme.updated_at).isoformat(),
            "stale": programme.is_stale,
        },
    }
    if detail:
        data["admissibility_checks"] = evaluated["admissibility"]["checks"]
        data["intakes"] = CatalogueIntakeSerializer(programme.study_intakes.all(), many=True).data
    return data


# ---------------------------------------------------------------------------
# Hand off to the agency (US-404)
# ---------------------------------------------------------------------------


class HandoffDisclosureSerializer(serializers.Serializer):
    version = serializers.CharField()
    text = serializers.CharField()


class HandoffRequestSerializer(serializers.Serializer):
    consent = serializers.BooleanField(
        help_text="Must be true: the candidate read and agreed to the disclosure."
    )
    disclosure_version = serializers.CharField(max_length=20)
    programme_ids = serializers.ListField(
        child=serializers.UUIDField(), required=False, default=list, max_length=20
    )
    message = serializers.CharField(max_length=2000, required=False, allow_blank=True, default="")


class HandoffProgrammeSerializer(serializers.ModelSerializer):
    institution = serializers.CharField(source="school.name", read_only=True)

    class Meta:
        model = Programme
        fields: tuple[str, ...] = ("id", "name", "institution")


class HandoffSerializer(serializers.ModelSerializer):
    programmes = HandoffProgrammeSerializer(many=True, read_only=True)

    class Meta:
        model = AgencyHandoff
        fields: tuple[str, ...] = (
            "id",
            "status",
            "programmes",
            "message",
            "disclosure_version",
            "consented_at",
            "closed_at",
            "created_at",
        )
        read_only_fields = fields


class StaffHandoffSerializer(serializers.ModelSerializer):
    """What the agency sees: the consented summary, nothing else of the profile."""

    programmes = HandoffProgrammeSerializer(many=True, read_only=True)
    candidate_name = serializers.SerializerMethodField()
    email = serializers.EmailField(source="candidate.user.email", read_only=True)
    phone = serializers.CharField(source="candidate.user.phone_e164", read_only=True)
    destination = serializers.SerializerMethodField()

    class Meta:
        model = AgencyHandoff
        fields: tuple[str, ...] = (
            "id",
            "status",
            "candidate_name",
            "email",
            "phone",
            "destination",
            "programmes",
            "message",
            "disclosure_version",
            "consented_at",
            "assigned_to",
            "staff_note",
            "closed_at",
            "created_at",
        )
        read_only_fields = tuple(f for f in fields if f not in ("status", "assigned_to", "staff_note"))

    def get_candidate_name(self, obj) -> str:
        user = obj.candidate.user
        return user.get_full_name() or user.identifier

    def get_destination(self, obj) -> str | None:
        active = obj.candidate.destinations.filter(active=True).first()
        return active.country if active else None

    def validate_assigned_to(self, user):
        if user is not None and not user.is_agency_staff:
            raise serializers.ValidationError("Assign the request to a member of staff.")
        return user
