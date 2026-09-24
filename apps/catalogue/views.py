"""Study search for candidates (US-401, US-403) and catalogue editing for researchers."""

from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status, viewsets
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.candidates import services as candidate_services
from apps.candidates.models import DESTINATIONS
from apps.sources.views import ResearchPermission

from . import services
from .models import Institution, Intake, Programme, Requirement, Scholarship
from .serializers import (
    CatalogueInstitutionSerializer,
    CatalogueIntakeSerializer,
    CatalogueProgrammeSerializer,
    CataloguePublicScholarshipSerializer,
    CatalogueRequirementSerializer,
    CatalogueScholarshipSerializer,
    programme_result,
)

PAGE_SIZE = 25


def _candidate(request):
    return candidate_services.get_or_create_candidate(request.user)


def _country(request, candidate) -> str | None:
    country = (request.query_params.get("country") or "").upper()
    if country:
        return country if country in DESTINATIONS else None
    active = candidate_services.active_destination(candidate)
    return active.country if active else None


class ProgrammeSearchView(APIView):
    @extend_schema(
        operation_id="ai_study_programmes_list",
        parameters=[
            OpenApiParameter("country", str, description="Defaults to the active destination."),
            OpenApiParameter("level", str, enum=list(Programme.Level.values)),
            OpenApiParameter("q", str, description="Words in the programme name or subject."),
            OpenApiParameter("language", str, description="Language of instruction, e.g. en, de."),
            OpenApiParameter("include_not_admissible", bool),
            OpenApiParameter("sort", str, enum=["cost_after_scholarships", "cost", "deadline", "name"]),
            OpenApiParameter("page", int),
        ],
        responses={200: dict},
    )
    def get(self, request):
        candidate = _candidate(request)
        country = _country(request, candidate)
        if country is None:
            return Response(
                {"detail": "Choose a destination first, or pass ?country=.", "code": "no_destination"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        params = request.query_params
        include = params.get("include_not_admissible") in ("1", "true")
        found = services.search(
            candidate,
            country=country,
            level=params.get("level") or None,
            query=(params.get("q") or "").strip(),
            language=params.get("language") or None,
            include_not_admissible=include,
            sort=params.get("sort") or "cost_after_scholarships",
        )
        try:
            page = max(1, int(params.get("page") or 1))
        except ValueError:
            page = 1
        window = found["results"][(page - 1) * PAGE_SIZE : page * PAGE_SIZE]
        converted = found["applicant"].converted
        return Response(
            {
                "country": country,
                "count": len(found["results"]),
                "page": page,
                "page_size": PAGE_SIZE,
                "results": [programme_result(programme, evaluated) for programme, evaluated in window],
                "not_shown": {"not_admissible": 0 if include else found["not_admissible"]},
                "your_grade": converted.as_dict() if converted else None,
            }
        )


class ProgrammeDetailView(APIView):
    @extend_schema(responses={200: dict})
    def get(self, request, programme_id):
        programme = get_object_or_404(services.programme_queryset(), pk=programme_id)
        applicant = services.applicant_for(_candidate(request))
        evaluated = services.evaluate(
            programme, applicant, services.route_costs_for(programme.institution.country)
        )
        return Response(programme_result(programme, evaluated, detail=True))


class ScholarshipSearchView(APIView):
    """Scholarships the candidate can hold, by nationality and level (US-403)."""

    @extend_schema(
        parameters=[
            OpenApiParameter("country", str),
            OpenApiParameter("level", str, enum=list(Programme.Level.values)),
        ],
        responses=CataloguePublicScholarshipSerializer(many=True),
    )
    def get(self, request):
        candidate = _candidate(request)
        country = (request.query_params.get("country") or "").upper() or None
        applicant = services.applicant_for(candidate)
        found = services.eligible_scholarships(
            applicant, country=country, level=request.query_params.get("level") or None
        )
        found = [s for s in found if s.institution_id is None]  # university awards show on their programmes
        return Response(CataloguePublicScholarshipSerializer(found, many=True).data)


class GradeView(APIView):
    """How your degree result was converted, with the working (principle A4)."""

    @extend_schema(responses={200: dict})
    def get(self, request):
        applicant = services.applicant_for(_candidate(request))
        return Response(
            {
                "degree": applicant.degree,
                "converted": applicant.converted.as_dict() if applicant.converted else None,
            }
        )


# --- Researchers --------------------------------------------------------------------------------


class _Research:
    permission_classes = [ResearchPermission]
    required_admin_permission = "can_research"


class StaffInstitutionViewSet(_Research, viewsets.ModelViewSet):
    serializer_class = CatalogueInstitutionSerializer
    queryset = Institution.objects.select_related("source")
    filterset_fields = ("country", "kind", "licensed_student_sponsor")
    search_fields = ("name", "city")


class StaffProgrammeViewSet(_Research, viewsets.ModelViewSet):
    serializer_class = CatalogueProgrammeSerializer
    queryset = Programme.objects.select_related("institution", "source").prefetch_related(
        "requirements", "intakes"
    )
    filterset_fields = ("institution", "level", "language", "is_active")
    search_fields = ("name", "subject", "institution__name")


class StaffRequirementViewSet(_Research, viewsets.ModelViewSet):
    serializer_class = CatalogueRequirementSerializer
    queryset = Requirement.objects.all()
    filterset_fields = ("programme", "kind")


class StaffIntakeViewSet(_Research, viewsets.ModelViewSet):
    serializer_class = CatalogueIntakeSerializer
    queryset = Intake.objects.all()
    filterset_fields = ("programme",)


class StaffScholarshipViewSet(_Research, viewsets.ModelViewSet):
    serializer_class = CatalogueScholarshipSerializer
    queryset = Scholarship.objects.select_related("source")
    filterset_fields = ("is_active", "automatic", "institution")
    search_fields = ("name", "provider")
