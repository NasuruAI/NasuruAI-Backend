"""Notification settings and push devices for the candidate.

The inbox itself is the agency's (``/api/notifications/``): every Nasuru AI
message is recorded there too. Quiet hours are shared with the agency app.
"""

from django.db import transaction
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.notifications import whatsapp
from apps.notifications.preferences import set_quiet_hours
from apps.notifications.serializers import WhatsAppConsentSerializer

from . import services
from .models import Device
from .serializers import DeviceSerializer, PreferenceChangesSerializer


class NotifyPreferencesView(APIView):
    @extend_schema(responses={200: dict})
    def get(self, request):
        return Response(services.describe(request.user))

    @extend_schema(request=PreferenceChangesSerializer, responses={200: dict})
    def put(self, request):
        body = PreferenceChangesSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            with transaction.atomic():
                for change in body.validated_data["changes"]:
                    services.set_preference(
                        request.user, change["category"], change["channel"], change["enabled"]
                    )
                if "quiet_hours" in body.validated_data:
                    hours = body.validated_data["quiet_hours"]
                    set_quiet_hours(request.user, hours["start"], hours["end"])
        except ValueError as exc:
            return Response({"detail": str(exc), "code": "not_allowed"}, status=status.HTTP_400_BAD_REQUEST)
        return Response(services.describe(request.user))


class NotifyWhatsAppView(APIView):
    """The candidate's WhatsApp number and consent, from notification settings.

    PUT saves the number they want messages on (normalised to +234…) and
    records their consent with it; DELETE stops WhatsApp messages. Both return
    the whole preferences picture, so the settings screen updates in one go.
    """

    @extend_schema(request=WhatsAppConsentSerializer, responses={200: dict})
    def put(self, request):
        body = WhatsAppConsentSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        if not whatsapp.state(request.user)["available"]:
            return Response(
                {"detail": "WhatsApp updates aren't available yet.", "code": "whatsapp_unavailable"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            whatsapp.connect(request.user, body.validated_data["number"])
        except whatsapp.InvalidNumber as exc:
            return Response(
                {"detail": str(exc), "code": "invalid_number", "number": [str(exc)]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(services.describe(request.user))

    @extend_schema(responses={200: dict})
    def delete(self, request):
        whatsapp.disconnect(request.user)
        return Response(services.describe(request.user))


class NotifyWhatsAppTestView(APIView):
    """Send one test message now, so the candidate sees WhatsApp working."""

    throttle_scope = "whatsapp_test"

    @extend_schema(request=None, responses={200: dict})
    def post(self, request):
        current = whatsapp.state(request.user)
        if not current["available"]:
            return Response(
                {"detail": "WhatsApp updates aren't available yet.", "code": "whatsapp_unavailable"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not (current["opted_in"] and current["number"]):
            return Response(
                {"detail": "Save your WhatsApp number first.", "code": "not_connected"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        sent, error = whatsapp.send_test(request.user)
        if not sent:
            return Response({"detail": error, "code": "not_sent"}, status=status.HTTP_502_BAD_GATEWAY)
        return Response(
            {"detail": f"Sent to {current['number_display']}. It should arrive in a few seconds."}
        )


class DeviceListView(APIView):
    @extend_schema(responses=DeviceSerializer(many=True))
    def get(self, request):
        return Response(DeviceSerializer(Device.objects.filter(user=request.user), many=True).data)

    @extend_schema(request=DeviceSerializer, responses={201: DeviceSerializer})
    def post(self, request):
        body = DeviceSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        device = services.register_device(
            request.user,
            **{k: body.validated_data[k] for k in ("token", "platform")},
            app_version=body.validated_data.get("app_version", ""),
        )
        return Response(DeviceSerializer(device).data, status=status.HTTP_201_CREATED)


class DeviceDetailView(APIView):
    @extend_schema(responses={204: None})
    def delete(self, request, device_id):
        Device.objects.filter(pk=device_id, user=request.user).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)
