"""Serializers for the plan API (apps.pathways.views)."""

from rest_framework import serializers

from .models import RouteCost, Todo


class TodoSerializer(serializers.ModelSerializer):
    route_code = serializers.CharField(source="route.code", default=None, read_only=True)
    evidence = serializers.SerializerMethodField()

    class Meta:
        model = Todo
        fields = (
            "id",
            "key",
            "title",
            "detail",
            "route_code",
            "status",
            "sort_order",
            "done_at",
            "version",
            "is_unknown",
            "confirmed_via",
            "evidence_note",
            "evidence",
        )

    def get_evidence(self, obj: Todo) -> dict | None:
        """The backing vault document (id + filename + kind) so the UI can link
        straight to the source; null for a self-confirmation or an open to-do."""
        doc = obj.evidence_document
        if doc is None:
            return None
        return {"id": str(doc.pk), "original_filename": doc.original_filename, "kind": doc.kind}


class ChoosePlanSerializer(serializers.Serializer):
    codes = serializers.ListField(child=serializers.SlugField(), min_length=1, max_length=2)


class AddTodoSerializer(serializers.Serializer):
    key = serializers.RegexField(
        r"^[a-z0-9][a-z0-9_.:-]{0,119}$",
        help_text="Stable per thing added, e.g. gb-skilled-worker:english or points:ca_crs:french-clb-7.",
    )
    title = serializers.CharField(max_length=300)
    detail = serializers.CharField(required=False, allow_blank=True, default="", max_length=2000)
    route = serializers.SlugField(required=False, allow_blank=True, default="")


class TodoUpdateSerializer(serializers.Serializer):
    version = serializers.IntegerField(min_value=1)
    done = serializers.BooleanField()
    # Proof, required only when marking done. "document" must name a vault file
    # (ownership is checked in the service); "self" is an explicit attestation.
    confirmed_via = serializers.ChoiceField(
        choices=Todo.ConfirmedVia.choices, required=False, allow_blank=True, default=""
    )
    evidence_document = serializers.UUIDField(required=False, allow_null=True, default=None)
    evidence_note = serializers.CharField(required=False, allow_blank=True, default="", max_length=300)

    def validate(self, attrs):
        if attrs["done"]:
            if not attrs.get("confirmed_via"):
                raise serializers.ValidationError(
                    {"confirmed_via": "Say how this is confirmed to mark it done."}
                )
            if attrs["confirmed_via"] == Todo.ConfirmedVia.DOCUMENT and not attrs.get("evidence_document"):
                raise serializers.ValidationError(
                    {"evidence_document": "Attach a document to confirm this with evidence."}
                )
        return attrs


class RouteCostSerializer(serializers.ModelSerializer):
    class Meta:
        model = RouteCost
        fields = (
            "id",
            "route",
            "category",
            "label",
            "amount",
            "currency",
            "per",
            "quantity",
            "optional",
            "source",
            "verified_at",
            "recheck_after",
        )
        read_only_fields = ("verified_at", "recheck_after")

    def validate_currency(self, value):
        return value.upper()
