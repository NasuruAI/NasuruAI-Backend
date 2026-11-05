from rest_framework import serializers

from .models import (
    Country,
    Programme,
    RequirementCategory,
    RequirementItem,
    School,
    SchoolRequirementSet,
)


class CountrySerializer(serializers.ModelSerializer):
    class Meta:
        model = Country
        fields: tuple[str, ...] = ("id", "name", "iso_code", "is_active")


class RequirementCategorySerializer(serializers.ModelSerializer):
    class Meta:
        model = RequirementCategory
        fields: tuple[str, ...] = ("id", "name", "slug", "description", "icon", "display_order", "is_active")


class RequirementItemSerializer(serializers.ModelSerializer):
    category_name = serializers.CharField(source="category.name", read_only=True)

    class Meta:
        model = RequirementItem
        fields: tuple[str, ...] = (
            "id",
            "requirement_set",
            "category",
            "category_name",
            "label",
            "description",
            "help_text",
            "is_required",
            "priority",
            "evidence_type",
            "accepted_file_types",
            "max_file_size_mb",
            "allow_multiple_files",
            "linked_form",
            "data_spec",
            "is_shareable",
            "shareable_key",
            "expires_after_months",
            "display_order",
            "due_offset_days",
            "is_active",
        )
        read_only_fields = ("id",)

    def validate(self, attrs):
        requirement_set = attrs.get("requirement_set") or getattr(self.instance, "requirement_set", None)
        if requirement_set and not requirement_set.is_editable:
            raise serializers.ValidationError(
                "This requirement set is published. Create a new version to change its items."
            )
        return attrs


class ProgrammeSerializer(serializers.ModelSerializer):
    school_name = serializers.CharField(source="school.name", read_only=True)

    class Meta:
        model = Programme
        fields: tuple[str, ...] = (
            "id",
            "school",
            "school_name",
            "name",
            "slug",
            "level",
            "duration_months",
            "tuition_amount",
            "tuition_currency",
            "language_of_instruction",
            "intakes",
            "application_opens",
            "application_deadline",
            "attributes",
            "is_active",
        )
        read_only_fields = ("id", "slug")


class PublicProgrammeSchoolSerializer(serializers.ModelSerializer):
    country_name = serializers.CharField(source="country.name", read_only=True, allow_null=True, default=None)
    country_code = serializers.CharField(
        source="country.iso_code", read_only=True, allow_null=True, default=None
    )
    province = serializers.SerializerMethodField()
    logo_url = serializers.SerializerMethodField()

    class Meta:
        model = School
        fields: tuple[str, ...] = (
            "id",
            "name",
            "kind",
            "country_name",
            "country_code",
            "city",
            "province",
            "website",
            "description",
            "logo_url",
        )

    def get_province(self, obj) -> str:
        return (obj.attributes or {}).get("applyboard", {}).get("province", "")

    def get_logo_url(self, obj) -> str:
        logo_url = (obj.attributes or {}).get("applyboard", {}).get("logo_url", "")
        if logo_url:
            return logo_url
        return obj.logo.url if obj.logo else ""


class PublicProgrammeApplyBoardSerializer(serializers.Serializer):
    program_level_label = serializers.CharField(required=False, allow_blank=True)
    min_length = serializers.IntegerField(required=False, allow_null=True)
    max_length = serializers.IntegerField(required=False, allow_null=True)
    program_intakes = serializers.ListField(child=serializers.DictField(), required=False)
    tags = serializers.ListField(child=serializers.CharField(), required=False)
    application_fee = serializers.JSONField(required=False, allow_null=True)
    application_enabled = serializers.BooleanField(required=False, allow_null=True)
    success_score = serializers.JSONField(required=False, allow_null=True)


class PublicProgrammeSerializer(serializers.ModelSerializer):
    school = PublicProgrammeSchoolSerializer(read_only=True)
    applyboard = PublicProgrammeApplyBoardSerializer(
        source="attributes.applyboard", read_only=True, default=dict
    )

    class Meta:
        model = Programme
        fields: tuple[str, ...] = (
            "id",
            "name",
            "level",
            "duration_months",
            "tuition_amount",
            "tuition_currency",
            "language_of_instruction",
            "intakes",
            "application_opens",
            "application_deadline",
            "school",
            "applyboard",
        )


class PublicProgrammeCountryOptionSerializer(serializers.Serializer):
    code = serializers.CharField()
    name = serializers.CharField()
    programme_count = serializers.IntegerField()


class PublicProgrammeFilterOptionsSerializer(serializers.Serializer):
    countries = PublicProgrammeCountryOptionSerializer(many=True)
    levels = serializers.ListField(child=serializers.DictField())
    school_types = serializers.ListField(child=serializers.DictField())
    currencies = serializers.ListField(child=serializers.CharField())


class SchoolSerializer(serializers.ModelSerializer):
    country_name = serializers.CharField(source="country.name", read_only=True, default=None)
    programmes = ProgrammeSerializer(many=True, read_only=True)
    requirement_version = serializers.SerializerMethodField()

    class Meta:
        model = School
        fields: tuple[str, ...] = (
            "id",
            "name",
            "slug",
            "kind",
            "country",
            "country_name",
            "city",
            "website",
            "logo",
            "description",
            "attributes",
            "is_active",
            "programmes",
            "requirement_version",
        )
        read_only_fields = ("id", "slug")

    def get_requirement_version(self, obj) -> int | None:
        current = obj.current_requirement_set
        return current.version if current else None


class StaffSchoolSerializer(SchoolSerializer):
    """Adds the commercial fields, which students must never see."""

    class Meta(SchoolSerializer.Meta):
        fields: tuple[str, ...] = (*SchoolSerializer.Meta.fields, "is_partner", "commission_notes")


class SchoolRequirementSetSerializer(serializers.ModelSerializer):
    items = RequirementItemSerializer(many=True, read_only=True)
    school_name = serializers.CharField(source="school.name", read_only=True, default=None)
    item_count = serializers.SerializerMethodField()

    class Meta:
        model = SchoolRequirementSet
        fields: tuple[str, ...] = (
            "id",
            "school",
            "school_name",
            "programme",
            "name",
            "version",
            "status",
            "is_template",
            "cloned_from",
            "notes",
            "change_note",
            "published_at",
            "items",
            "item_count",
            "created_at",
        )
        read_only_fields = ("id", "version", "status", "published_at", "cloned_from", "created_at")

    def get_item_count(self, obj) -> int:
        return obj.items.filter(is_active=True).count()
