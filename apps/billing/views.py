"""Plans for the pricing page, the candidate's subscription, and plan prices for staff."""

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from drf_spectacular.utils import extend_schema
from rest_framework import serializers, status, viewsets
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.permissions import HasAdminPermission
from apps.candidates import services as candidate_services
from apps.core.idempotency import idempotent

from . import services
from .models import Plan


class PlanSerializer(serializers.ModelSerializer):
    purchasable = serializers.BooleanField(source="is_purchasable", read_only=True)

    class Meta:
        model = Plan
        fields = (
            "code",
            "name",
            "tagline",
            "price_amount",
            "currency",
            "period",
            "duration_days",
            "auto_renew",
            "limits",
            "features",
            "purchasable",
        )


class StaffPlanSerializer(serializers.ModelSerializer):
    class Meta:
        model = Plan
        fields = (
            "id",
            "code",
            "name",
            "tagline",
            "price_amount",
            "currency",
            "period",
            "duration_days",
            "auto_renew",
            "limits",
            "features",
            "is_active",
            "display_order",
        )


class CheckoutSerializer(serializers.Serializer):
    plan = serializers.SlugField()
    gateway = serializers.CharField(required=False, allow_blank=True)


def _client_ip(request) -> str | None:
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    return forwarded.split(",")[0].strip() if forwarded else request.META.get("REMOTE_ADDR")


class PlansView(APIView):
    """What the pricing page shows. Prices come from the plan rows: the number
    on the page is the number the gateway charges."""

    permission_classes = [AllowAny]
    authentication_classes: list = []

    @extend_schema(responses=PlanSerializer(many=True))
    def get(self, request):
        return Response(PlanSerializer(services.purchasable_plans(), many=True).data)


class SubscriptionView(APIView):
    @extend_schema(responses={200: dict})
    def get(self, request):
        candidate = candidate_services.get_or_create_candidate(request.user)
        return Response(services.entitlements(candidate))


class CheckoutView(APIView):
    @extend_schema(request=CheckoutSerializer, responses={201: dict})
    @idempotent()
    def post(self, request):
        body = CheckoutSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        candidate = candidate_services.get_or_create_candidate(request.user)
        try:
            order, url = services.start_checkout(
                candidate,
                body.validated_data["plan"],
                gateway=body.validated_data.get("gateway") or None,
                # Server-chosen: never a client-supplied redirect target.
                callback_url=f"{settings.FRONTEND_BASE_URL}/ai/billing/callback",
                ip_address=_client_ip(request),
            )
        except services.NotForSale as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=status.HTTP_400_BAD_REQUEST)
        except DjangoValidationError as exc:
            return Response(
                {"detail": exc.messages[0] if exc.messages else str(exc), "code": "payment_unavailable"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(
            {"order_id": str(order.pk), "reference": order.payment.reference, "checkout_url": url},
            status=status.HTTP_201_CREATED,
        )


class CancelView(APIView):
    @extend_schema(request=None, responses={200: dict})
    def post(self, request):
        candidate = candidate_services.get_or_create_candidate(request.user)
        if services.cancel(candidate) is None:
            return Response(
                {"detail": "You have no active subscription.", "code": "no_subscription"}, status=404
            )
        return Response(services.entitlements(candidate))


class StaffPlanViewSet(viewsets.ModelViewSet):
    """Prices sit with whoever holds the gateway keys (as for the access fee)."""

    permission_classes = [HasAdminPermission]
    required_admin_permission = "can_manage_payment_config"
    serializer_class = StaffPlanSerializer
    queryset = Plan.objects.all()
    http_method_names = ["get", "post", "patch", "head", "options"]
