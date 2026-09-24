"""Serializers for the catalogue: candidate search results and researcher editing."""

from django.db import transaction
from rest_framework import serializers

from .models import AgencyHandoff, Institution, Intake, Programme, Requirement, Scholarship
from .signals import deadline_changed

_SOURCED = ("source", "verified_at", "recheck_after")


class CatalogueInstitutionSerializer(serializers.ModelSerializer):
    class Meta:
        model = Institution
        fields: tuple[str, ...] = (
            "id",
            "name",
            "country",
            "city",
            "kind",
            "is_public",
            "website",
            "licensed_student_sponsor",
            "dli_number",
            "identifiers",
            *_SOURCED,
        )
        read_only_fields = ("verified_at", "recheck_after")

    def validate_country(self, value):
        return value.upper()

    def validate(self, attrs):
        from apps.jobs.normalize import normalize_name

        name = attrs.get("name") or getattr(self.instance, "name", "")
        attrs["normalized_name"] = normalize_name(name)
        return attrs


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
    requirements = CatalogueRequirementSerializer(many=True, read_only=True)
    intakes = CatalogueIntakeSerializer(many=True, read_only=True)

    class Meta:
        model = Programme
        fields: tuple[str, ...] = (
            "id",
            "institution",
            "name",
            "level",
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
            "is_active",
            "requirements",
            "intakes",
            *_SOURCED,
        )
        read_only_fields = ("verified_at", "recheck_after")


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
            "source_name",
            "source_url",
            "verified_at",
            "stale",
        )


def programme_result(programme: Programme, evaluated: dict, *, detail: bool = False) -> dict:
    institution = programme.institution
    data = {
        "id": str(programme.pk),
        "name": programme.name,
        "level": programme.level,
        "subject": programme.subject,
        "language": programme.language,
        "duration_months": programme.duration_months,
        "url": programme.url,
        "institution": {
            "id": str(institution.pk),
            "name": institution.name,
            "city": institution.city,
            "country": institution.country,
        },
        "admissibility": evaluated["admissibility"]["status"],
        "cost": evaluated["cost"],
        "flags": evaluated["flags"],
        "next_intake": evaluated["next_intake"],
        "scholarships": evaluated["scholarships"],
        "source": {
            "name": programme.source.name,
            "url": programme.source.url,
            "verified_at": programme.verified_at.isoformat(),
            "stale": programme.is_stale,
        },
    }
    if detail:
        data["admissibility_checks"] = evaluated["admissibility"]["checks"]
        data["intakes"] = CatalogueIntakeSerializer(programme.intakes.all(), many=True).data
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
    institution = serializers.CharField(source="institution.name", read_only=True)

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
