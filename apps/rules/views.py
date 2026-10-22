"""Eligibility for the candidate, route pages for everyone, the rule editor for researchers."""

from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, extend_schema
from pydantic import ValidationError
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView

from apps.candidates import services as candidate_services
from apps.candidates.models import DESTINATIONS
from apps.sources.views import ResearchPermission

from . import context, engine, points, services
from .context import VARIABLES
from .models import EligibilityResult, NationalityGate, Route, RuleVersion
from .serializers import (
    ApproveSerializer,
    CompareRowSerializer,
    EligibilityChangeSerializer,
    EligibilityDetailSerializer,
    EligibilityListSerializer,
    EligibilityToolSerializer,
    PointsOverridesSerializer,
    PointsResultSerializer,
    PointsToolSerializer,
    PublicChangeSerializer,
    RejectSerializer,
    RouteDetailSerializer,
    RouteSummarySerializer,
    RuleVersionSerializer,
    StaffGateSerializer,
    StaffRouteSerializer,
)

Status = EligibilityResult.Status
BEST_ORDER: dict[object, int] = {
    Status.ELIGIBLE: 0,
    Status.ELIGIBLE_IF: 1,
    Status.NOT_ELIGIBLE: 2,
    Status.BLOCKED: 3,
}


def _fresh_results(candidate):
    """Results for every active route, recomputed inline if anything moved.
    Evaluation is pure Python over a few dozen routes: well inside the 2 s
    target, so the candidate never waits for a queue to see their answer."""
    if not engine.results_are_current(candidate):
        engine.compute_for_candidate(candidate)
    return candidate.eligibility.select_related("route").filter(route__is_active=True)


class EligibilityView(APIView):
    @extend_schema(
        operation_id="ai_eligibility_list",
        parameters=[OpenApiParameter("country", str, description="Defaults to your active destination.")],
        responses=EligibilityListSerializer,
    )
    def get(self, request):
        candidate = candidate_services.get_or_create_candidate(request.user)
        country = (request.query_params.get("country") or "").upper()
        if not country:
            active = candidate_services.active_destination(candidate)
            if active is None:
                return Response(
                    {"detail": "Choose a destination first.", "code": "no_destination"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            country = active.country
        if country not in DESTINATIONS:
            return Response({"detail": "Unknown destination.", "code": "unsupported_destination"}, status=400)
        results = sorted(
            _fresh_results(candidate).filter(route__country=country),
            # Blocked routes first (principles A2: the honest answer comes first);
            # otherwise route order, never "good news first".
            key=lambda r: (r.status != Status.BLOCKED, r.route.display_order, r.route.name),
        )
        candidate.refresh_from_db(fields=["profile_version"])
        return Response(
            EligibilityListSerializer(
                {
                    "country": country,
                    "ruleset_version": engine.current_ruleset_version(),
                    "profile_version": candidate.profile_version,
                    "results": results,
                }
            ).data
        )


class EligibilityDetailView(APIView):
    @extend_schema(responses=EligibilityDetailSerializer)
    def get(self, request, route_code):
        candidate = candidate_services.get_or_create_candidate(request.user)
        result = get_object_or_404(_fresh_results(candidate), route__code=route_code)
        return Response(EligibilityDetailSerializer(result).data)


class CompareView(APIView):
    """All seven countries side by side (M0-4). Looking never counts as a switch."""

    @extend_schema(responses=CompareRowSerializer(many=True))
    def get(self, request):
        candidate = candidate_services.get_or_create_candidate(request.user)
        by_country: dict[str, list] = {code: [] for code in DESTINATIONS}
        for result in _fresh_results(candidate):
            by_country.setdefault(result.route.country, []).append(result)
        rows = []
        for code, name in DESTINATIONS.items():
            results = by_country.get(code, [])
            best = min(results, key=lambda r: (BEST_ORDER[r.status], r.route.display_order), default=None)
            counts = dict.fromkeys(Status.values, 0)
            for result in results:
                counts[result.status] += 1
            rows.append(
                {
                    "country": code,
                    "name": name,
                    "best_status": best.status if best else None,
                    "best_route": best.route if best else None,
                    "counts": counts,
                }
            )
        rows.sort(key=lambda row: (BEST_ORDER.get(row["best_status"], 9), row["name"]))
        return Response(CompareRowSerializer(rows, many=True).data)


class ChangesView(APIView):
    @extend_schema(responses=EligibilityChangeSerializer(many=True))
    def get(self, request):
        candidate = candidate_services.get_or_create_candidate(request.user)
        changes = candidate.eligibility_changes.select_related("route")[:50]
        return Response(EligibilityChangeSerializer(changes, many=True).data)


# --- Public route pages ----------------------------------------------------------


class RouteListView(APIView):
    permission_classes = [AllowAny]
    authentication_classes: list = []

    @extend_schema(parameters=[OpenApiParameter("country", str)], responses=RouteSummarySerializer(many=True))
    def get(self, request):
        routes = Route.objects.filter(is_active=True)
        if country := (request.query_params.get("country") or "").upper():
            routes = routes.filter(country=country)
        return Response(RouteSummarySerializer(routes, many=True).data)


class PublicChangelogView(APIView):
    """The public changelog (web.md §2 /changes): recently published rule
    changes, newest first, each with its source. Not personalised."""

    permission_classes = [AllowAny]
    authentication_classes: list = []
    throttle_classes = [AnonRateThrottle]

    @extend_schema(responses=PublicChangeSerializer(many=True))
    def get(self, request):
        versions = (
            RuleVersion.objects.filter(status=RuleVersion.Status.PUBLISHED)
            .select_related("route", "source")
            .order_by("-effective_from", "-approved_at")[:50]
        )
        return Response(PublicChangeSerializer(versions, many=True).data)


class RouteDetailView(APIView):
    """The requirements in force today, each with its source (route guides, web.md §3.4)."""

    permission_classes = [AllowAny]
    authentication_classes: list = []

    @extend_schema(responses=RouteDetailSerializer)
    def get(self, request, route_code):
        route = get_object_or_404(Route.objects.prefetch_related("leads_to"), code=route_code, is_active=True)
        today = timezone.localdate()
        rules = engine.rules_in_force([route.pk], today).get(route.pk, [])
        gates = engine.gates_in_force([route.pk], today).get(route.pk, [])
        return Response(RouteDetailSerializer(route, context={"rules": rules, "gates": gates}).data)


# --- Staff: the rule editor ------------------------------------------------------------


class _Research(APIView):
    permission_classes = [ResearchPermission]
    required_admin_permission = "can_research"


def _workflow_error(exc: services.RuleWorkflowError) -> Response:
    return Response({"detail": str(exc), "code": exc.code}, status=status.HTTP_409_CONFLICT)


class StaffRouteViewSet(_Research, viewsets.ModelViewSet):
    serializer_class = StaffRouteSerializer
    queryset = Route.objects.all()
    filterset_fields = ("country", "family", "is_active")
    search_fields = ("code", "name")


class StaffRuleVersionViewSet(_Research, viewsets.ModelViewSet):
    """Drafts are editable; published versions never change (a new draft replaces them)."""

    serializer_class = RuleVersionSerializer
    filterset_fields = ("route", "key", "status")
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]

    def get_queryset(self):
        return RuleVersion.objects.select_related("route", "source", "drafted_by", "approved_by").order_by(
            "route__code", "key", "-effective_from"
        )

    def perform_create(self, serializer):
        data = dict(serializer.validated_data)
        route, key = data.pop("route"), data.pop("key")
        serializer.instance = services.create_draft(route=route, key=key, user=self.request.user, **data)

    def partial_update(self, request, *args, **kwargs):
        draft = self.get_object()
        serializer = self.get_serializer(draft, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        try:
            services.update_draft(draft, **serializer.validated_data)
        except services.RuleWorkflowError as exc:
            return _workflow_error(exc)
        return Response(self.get_serializer(draft).data)

    def destroy(self, request, *args, **kwargs):
        draft = self.get_object()
        if draft.status not in (RuleVersion.Status.DRAFT, RuleVersion.Status.REJECTED):
            return _workflow_error(services.InvalidTransition("Only unpublished drafts can be deleted."))
        draft.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(request=None, responses=RuleVersionSerializer)
    @action(detail=True, methods=["post"])
    def submit(self, request, pk=None):
        try:
            draft = services.submit(pk, request.user)
        except services.RuleWorkflowError as exc:
            return _workflow_error(exc)
        return Response(self.get_serializer(draft).data)

    @extend_schema(request=ApproveSerializer, responses=RuleVersionSerializer)
    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        body = ApproveSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            version = services.approve(pk, request.user, **body.validated_data)
        except services.RuleWorkflowError as exc:
            return _workflow_error(exc)
        return Response(self.get_serializer(version).data)

    @extend_schema(request=RejectSerializer, responses=RuleVersionSerializer)
    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        body = RejectSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            version = services.reject(pk, request.user, body.validated_data["note"])
        except services.RuleWorkflowError as exc:
            return _workflow_error(exc)
        return Response(self.get_serializer(version).data)

    @extend_schema(request=None, responses={200: dict})
    @action(detail=True, methods=["post"])
    def preview(self, request, pk=None):
        return Response(services.preview_impact(self.get_object()))


class StaffGateViewSet(_Research, viewsets.ModelViewSet):
    serializer_class = StaffGateSerializer
    queryset = NationalityGate.objects.select_related("route", "source")
    filterset_fields = ("route", "nationality")


class StaffVariablesView(APIView):
    """Every context variable a rule may read, for the editor's autocomplete."""

    permission_classes = [ResearchPermission]
    required_admin_permission = "can_research"

    @extend_schema(responses={200: dict})
    def get(self, request):
        return Response(VARIABLES)


# --- Points calculators (M1-10) ---------------------------------------------------------

CRS_CUTOFF_FACT = "ca.express_entry.latest_cutoff"


def _points_response(result) -> Response:
    from apps.sources.models import Fact

    data = result.as_dict()
    data["reference"] = None
    if result.scheme == points.Scheme.CA_CRS:
        fact = Fact.objects.select_related("source").filter(key=CRS_CUTOFF_FACT).first()
        if fact is not None:
            # The latest draw, as recorded by a researcher with its source; never a guess.
            data["reference"] = {"label": fact.label, "value": fact.value, **fact.provenance()}
    return Response(PointsResultSerializer(data).data)


def _points_error(exc) -> Response:
    if isinstance(exc, points.NoScheme):
        return Response({"detail": str(exc), "code": "no_scheme"}, status=status.HTTP_404_NOT_FOUND)
    return Response(
        {
            "detail": "Some inputs are not valid.",
            "code": "invalid_inputs",
            "errors": exc.errors(include_url=False),
        },
        status=status.HTTP_400_BAD_REQUEST,
    )


class PointsView(APIView):
    """Your score, computed from your confirmed profile; POST to try what-ifs.
    What-ifs never write anything."""

    @extend_schema(responses=PointsResultSerializer)
    def get(self, request, scheme):
        return self._run(request, scheme, None)

    @extend_schema(request=PointsOverridesSerializer, responses=PointsResultSerializer)
    def post(self, request, scheme):
        body = PointsOverridesSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        return self._run(request, scheme, body.validated_data["overrides"])

    def _run(self, request, scheme, overrides):
        if scheme not in points.INPUT_SCHEMAS:
            return Response(
                {"detail": "Unknown points scheme.", "code": "no_scheme"}, status=status.HTTP_404_NOT_FOUND
            )
        candidate = candidate_services.get_or_create_candidate(request.user)
        try:
            result = points.for_profile(scheme, candidate_services.confirmed_profile(candidate), overrides)
        except (points.NoScheme, ValidationError) as exc:
            return _points_error(exc)
        return _points_response(result)


class PointsToolView(APIView):
    """The free public calculators (web.md §3.3): typed-in inputs, no account."""

    permission_classes = [AllowAny]
    authentication_classes: list = []

    @extend_schema(request=PointsToolSerializer, responses=PointsResultSerializer)
    def post(self, request, scheme):
        if scheme not in points.INPUT_SCHEMAS:
            return Response(
                {"detail": "Unknown points scheme.", "code": "no_scheme"}, status=status.HTTP_404_NOT_FOUND
            )
        body = PointsToolSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            inputs = points.validate_inputs(scheme, body.validated_data["inputs"])
            result = points.calculate(scheme, inputs)
        except (points.NoScheme, ValidationError) as exc:
            return _points_error(exc)
        return _points_response(result)


def _profile_from_answers(data: dict) -> dict:
    """Build a transient confirmed-profile dict (apps.rules.context.build's
    input) from the public tool's typed answers. Unanswered fields are left
    out so the evaluator reads them as UNKNOWN, not 'no'."""
    questionnaire = {
        "nationality": (data.get("nationality") or "NG").upper(),
        "second_nationality": None,
        "age": data.get("age"),
        "marital_status": None,
        "dependants": data.get("dependants") or 0,
        "partner_accompanying": None,
        "savings_band": data.get("savings_band") or None,
        "previous_refusals": None,
        "open_to_study": None,
        "open_to_retrain": None,
    }
    return {
        "derived": {"months_of_experience": (data.get("work_years") or 0) * 12},
        "questionnaire": questionnaire,
        "education": [{"level": data["education"]}] if data.get("education") else [],
        "test_scores": [],
        "languages": [{"language": "english", "level": data["english"]}] if data.get("english") else [],
        "occupation": None,
    }


class EligibilityToolView(APIView):
    """The free public eligibility check (web.md §3.3): typed answers, no
    account, nothing stored. Evaluates the destination's routes with the same
    engine the signed-in list uses."""

    permission_classes = [AllowAny]
    authentication_classes: list = []
    throttle_classes = [AnonRateThrottle]

    @extend_schema(request=EligibilityToolSerializer, responses=EligibilityListSerializer)
    def post(self, request):
        body = EligibilityToolSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        country = body.validated_data["country"].upper()
        if country not in DESTINATIONS:
            return Response(
                {"detail": "Unknown destination.", "code": "unsupported_destination"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        today = timezone.localdate()
        ctx = context.build(_profile_from_answers(body.validated_data), today=today)
        routes = list(Route.objects.filter(is_active=True, country=country))
        route_ids = [route.pk for route in routes]
        rules = engine.rules_in_force(route_ids, today)
        gates = engine.gates_in_force(route_ids, today)
        now = timezone.now()
        results = []
        for route in routes:
            result = engine.evaluate_route(ctx, rules.get(route.pk, []), gates.get(route.pk, []))
            results.append(
                EligibilityResult(
                    route=route,
                    status=result.status,
                    gaps=result.gaps,
                    reasons=result.reasons,
                    uses_stale_rules=result.uses_stale_rules,
                    computed_at=now,
                )
            )
        # Blocked routes first (principles A2: the honest answer comes first).
        results.sort(key=lambda r: (r.status != Status.BLOCKED, r.route.display_order, r.route.name))
        return Response(
            EligibilityListSerializer(
                {
                    "country": country,
                    "ruleset_version": engine.current_ruleset_version(),
                    "profile_version": 0,
                    "results": results,
                }
            ).data
        )
