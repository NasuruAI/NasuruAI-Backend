from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Count, Q
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.filters import OrderingFilter, SearchFilter
from rest_framework.generics import ListAPIView
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView
from rest_framework.viewsets import ModelViewSet, ReadOnlyModelViewSet

from apps.accounts.permissions import HasAdminPermission, is_staff_user

from .filters import PublicProgrammeFilter
from .models import (
    Country,
    Programme,
    RequirementCategory,
    RequirementItem,
    School,
    SchoolRequirementSet,
)
from .serializers import (
    CountrySerializer,
    ProgrammeSerializer,
    PublicProgrammeFilterOptionsSerializer,
    PublicProgrammeSerializer,
    RequirementCategorySerializer,
    RequirementItemSerializer,
    SchoolRequirementSetSerializer,
    SchoolSerializer,
    StaffSchoolSerializer,
)


class SchoolViewSet(ModelViewSet):
    """Schools. Students read; staff with can_manage_schools write."""

    permission_classes = [IsAuthenticated, HasAdminPermission]
    required_admin_permission = "can_manage_schools"
    filterset_fields = ["country", "kind", "is_active", "is_partner"]
    search_fields = ["name", "city"]
    ordering_fields = ["name", "created_at"]

    def get_permissions(self):
        if self.request.method in ("GET", "HEAD", "OPTIONS"):
            return [IsAuthenticated()]
        return super().get_permissions()

    def get_serializer_class(self):
        # Commission terms are staff-only, so the serializer differs by audience.
        return StaffSchoolSerializer if is_staff_user(self.request.user) else SchoolSerializer

    def get_queryset(self):
        qs = School.objects.select_related("country").prefetch_related("programmes")
        if not is_staff_user(self.request.user):
            qs = qs.filter(is_active=True, archived_at__isnull=True)
        return qs.order_by("name")

    def perform_create(self, serializer):
        serializer.save(created_by=self.request.user)

    @action(detail=True, methods=["get"], url_path="requirements")
    def requirements(self, request, pk=None):
        """The live requirement set — what a student would be asked for today."""
        current = self.get_object().current_requirement_set
        if current is None:
            return Response(
                {"detail": "No published requirement set for this school yet."},
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response(SchoolRequirementSetSerializer(current).data)


class ProgrammeViewSet(ModelViewSet):
    serializer_class = ProgrammeSerializer
    permission_classes = [IsAuthenticated, HasAdminPermission]
    required_admin_permission = "can_manage_schools"
    filterset_fields = ["school", "level", "is_active"]
    search_fields = ["name", "school__name"]

    def get_permissions(self):
        if self.request.method in ("GET", "HEAD", "OPTIONS"):
            return [IsAuthenticated()]
        return super().get_permissions()

    def get_queryset(self):
        return Programme.objects.select_related("school").order_by("school__name", "name")


class RequirementCategoryViewSet(ModelViewSet):
    serializer_class = RequirementCategorySerializer
    permission_classes = [IsAuthenticated, HasAdminPermission]
    required_admin_permission = "can_manage_schools"
    queryset = RequirementCategory.objects.all()

    def get_permissions(self):
        if self.request.method in ("GET", "HEAD", "OPTIONS"):
            return [IsAuthenticated()]
        return super().get_permissions()


class CountryViewSet(ReadOnlyModelViewSet):
    serializer_class = CountrySerializer
    permission_classes = [IsAuthenticated]
    queryset = Country.objects.filter(is_active=True)


class PublicProgrammePagination(PageNumberPagination):
    page_size = 24
    page_size_query_param = "page_size"
    max_page_size = 48


class PublicProgrammeSearchFilter(SearchFilter):
    search_param = "q"


class PublicProgrammeListView(ListAPIView):
    """Public school and programme discovery, kept separate from student APIs."""

    serializer_class = PublicProgrammeSerializer
    permission_classes = [AllowAny]
    throttle_classes = [AnonRateThrottle]
    pagination_class = PublicProgrammePagination
    filter_backends = [DjangoFilterBackend, PublicProgrammeSearchFilter, OrderingFilter]
    filterset_class = PublicProgrammeFilter
    search_param = "q"
    search_fields = ["name", "school__name", "school__city", "school__country__name"]
    ordering_fields = [
        "name",
        "school__name",
        "tuition_amount",
        "duration_months",
        "application_deadline",
    ]
    ordering = ["school__name", "name", "pk"]
    queryset = Programme.objects.none()

    def filter_queryset(self, queryset):
        params = self.request.query_params
        currency = params.get("currency", "").strip()
        tuition_min = params.get("tuition_min")
        tuition_max = params.get("tuition_max")
        duration_min = params.get("duration_min")
        duration_max = params.get("duration_max")
        ordering = params.get("ordering", "")
        errors = {}
        if (tuition_min or tuition_max or "tuition_amount" in ordering) and not currency:
            errors["currency"] = "Choose a tuition currency when filtering or sorting tuition."
        if tuition_min and tuition_max:
            try:
                if float(tuition_min) > float(tuition_max):
                    errors["tuition_max"] = "Maximum tuition must not be less than minimum tuition."
            except ValueError:
                pass
        if duration_min and duration_max:
            try:
                if float(duration_min) > float(duration_max):
                    errors["duration_max"] = "Maximum duration must not be less than minimum duration."
            except ValueError:
                pass
        if params.get("deadline_after") and params.get("deadline_before"):
            if params["deadline_after"] > params["deadline_before"]:
                errors["deadline_before"] = "Deadline upper bound must not precede the lower bound."
        if errors:
            raise DRFValidationError(errors)
        return super().filter_queryset(queryset)

    def get_queryset(self):
        return (
            Programme.objects.filter(
                is_active=True,
                archived_at__isnull=True,
                school__is_active=True,
                school__archived_at__isnull=True,
            )
            .select_related("school", "school__country")
            .order_by(*self.ordering)
        )


class PublicProgrammeFilterOptionsView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [AnonRateThrottle]

    @extend_schema(responses=PublicProgrammeFilterOptionsSerializer)
    def get(self, request):
        active_programmes = Q(
            schools__programmes__is_active=True,
            schools__programmes__archived_at__isnull=True,
        )
        countries = (
            Country.objects.filter(
                is_active=True,
                schools__is_active=True,
                schools__archived_at__isnull=True,
            )
            .filter(active_programmes)
            .annotate(programme_count=Count("schools__programmes", filter=active_programmes, distinct=True))
            .values("iso_code", "name", "programme_count")
            .order_by("name")
        )
        data = {
            "countries": [
                {
                    "code": country["iso_code"],
                    "name": country["name"],
                    "programme_count": country["programme_count"],
                }
                for country in countries
            ],
            "levels": [{"value": value, "label": label} for value, label in Programme.Level.choices],
            "school_types": [{"value": value, "label": label} for value, label in School.Kind.choices],
            "currencies": list(
                Programme.objects.filter(
                    is_active=True,
                    archived_at__isnull=True,
                    school__is_active=True,
                    school__archived_at__isnull=True,
                )
                .exclude(tuition_currency="")
                .order_by("tuition_currency")
                .values_list("tuition_currency", flat=True)
                .distinct()
            ),
        }
        return Response(PublicProgrammeFilterOptionsSerializer(data).data)


class RequirementSetViewSet(ModelViewSet):
    """Versioned requirement sets, with publish / clone / new-version (plan §7.2)."""

    serializer_class = SchoolRequirementSetSerializer
    permission_classes = [HasAdminPermission]
    required_admin_permission = "can_manage_schools"
    filterset_fields = ["school", "programme", "status", "is_template"]
    search_fields = ["name", "school__name"]

    def get_queryset(self):
        return (
            SchoolRequirementSet.objects.select_related("school", "programme")
            .prefetch_related("items__category")
            .order_by("-created_at")
        )

    def perform_create(self, serializer):
        serializer.save(created_by=self.request.user)

    def perform_destroy(self, instance):
        if instance.checklist_instances.exists():
            from rest_framework.exceptions import PermissionDenied

            raise PermissionDenied(
                "Students' checklists were generated from this version. Archive it instead of deleting."
            )
        instance.delete()

    @action(detail=True, methods=["post"])
    def publish(self, request, pk=None):
        try:
            requirement_set = self.get_object()
            requirement_set.publish(user=request.user)
        except DjangoValidationError as exc:
            return Response(
                {"detail": exc.messages[0] if exc.messages else str(exc)},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(self.get_serializer(requirement_set).data)

    @action(detail=True, methods=["post"])
    def clone(self, request, pk=None):
        """Clone a template or an existing set onto a school (plan §4.1)."""
        source = self.get_object()
        school_id = request.data.get("school")
        programme_id = request.data.get("programme")
        school = School.objects.filter(pk=school_id).first() if school_id else None
        programme = Programme.objects.filter(pk=programme_id).first() if programme_id else None
        if school is None and programme is None:
            return Response(
                {"detail": "Provide a school or a programme to clone onto."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        clone = source.clone(
            school=school, programme=programme, name=request.data.get("name", ""), user=request.user
        )
        return Response(self.get_serializer(clone).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"], url_path="new-version")
    def new_version(self, request, pk=None):
        try:
            draft = self.get_object().create_new_version(
                user=request.user, change_note=request.data.get("change_note", "")
            )
        except DjangoValidationError as exc:
            return Response(
                {"detail": exc.messages[0] if exc.messages else str(exc)},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(self.get_serializer(draft).data, status=status.HTTP_201_CREATED)


class RequirementItemViewSet(ModelViewSet):
    serializer_class = RequirementItemSerializer
    permission_classes = [HasAdminPermission]
    required_admin_permission = "can_manage_schools"
    filterset_fields = ["requirement_set", "category", "is_required", "is_active"]

    def get_queryset(self):
        return RequirementItem.objects.select_related("category", "requirement_set").order_by(
            "category__display_order", "display_order"
        )
