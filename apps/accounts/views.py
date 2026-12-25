from django.db import transaction
from django.utils import timezone
from django.utils.decorators import method_decorator
from drf_spectacular.utils import OpenApiResponse, extend_schema, inline_serializer
from rest_framework import serializers, status
from rest_framework.decorators import action
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.viewsets import ModelViewSet

from apps.core import audit
from apps.core.errors import ApiErrors
from apps.notifications import whatsapp

from . import mfa, phone_auth
from .models import EmailVerificationToken, StudentProfile, User
from .permissions import HasAdminPermission
from .serializers import (
    AddPhoneSerializer,
    AdminProfileSerializer,
    LoginSerializer,
    MfaCodeSerializer,
    MfaStatusSerializer,
    PasswordChangeSerializer,
    PasswordResetConfirmSerializer,
    PasswordResetRequestSerializer,
    PhoneAuthResultSerializer,
    PhoneCodeRequestSerializer,
    PhoneCodeSentSerializer,
    PhoneVerifySerializer,
    SignupSerializer,
    StudentProfileSerializer,
    UserSerializer,
)
from .services import consume_token, issue_jwt, send_password_reset, send_verification_email


def _client_ip(request):
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    return forwarded.split(",")[0].strip() if forwarded else request.META.get("REMOTE_ADDR")


class SignupView(APIView):
    """Public registration. Rate-limited — an unprotected public signup form
    gets scraped and spammed (plan §10)."""

    permission_classes = [AllowAny]
    # No session auth on a pre-auth endpoint: the request carries no Bearer
    # token, so DRF's SessionAuthentication would pick up any stray `sessionid`
    # cookie (e.g. from Django admin on this domain) and enforce CSRF, turning a
    # normal signup into a 403. JWT is issued here, not required to reach it.
    authentication_classes: list = []
    throttle_scope = "signup"

    @extend_schema(request=SignupSerializer, responses={201: UserSerializer})
    def post(self, request):
        serializer = SignupSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        user = serializer.save()
        send_verification_email(user)
        audit.record("create", target=user, actor=user, target_label=f"Signup: {user.identifier}")
        return Response(
            {"user": UserSerializer(user).data, "tokens": issue_jwt(user)},
            status=status.HTTP_201_CREATED,
        )


class LoginView(APIView):
    permission_classes = [AllowAny]
    # See SignupView: opt out of SessionAuthentication so a stray `sessionid`
    # cookie can't trigger a CSRF PermissionDenied (403 "forbidden") on login.
    authentication_classes: list = []
    throttle_scope = "login"

    @extend_schema(request=LoginSerializer, responses={200: UserSerializer})
    def post(self, request):
        serializer = LoginSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        user = serializer.validated_data["user"]

        # Second factor, checked only once the password is already correct — so
        # this never reveals whether an account exists or has MFA switched on.
        if mfa.has_mfa(user):
            code = serializer.validated_data.get("otp", "")
            if not code:
                raise ApiErrors.mfa_required()
            if not mfa.verify(user, code):
                audit.record("mfa_failed", target=user, actor=user)
                raise ApiErrors.mfa_invalid()
        elif mfa.is_required_for(user):
            # A staff account with no second factor can still sign in, but only
            # to reach the enrolment screen. The permission class does the rest.
            audit.record("mfa_missing_on_staff_login", target=user, actor=user)

        user.last_login = timezone.now()
        user.last_login_ip = _client_ip(request)
        user.save(update_fields=["last_login", "last_login_ip"])
        audit.record("login", target=user, actor=user)

        return Response({"user": UserSerializer(user).data, "tokens": issue_jwt(user)})


class VerifyEmailView(APIView):
    permission_classes = [AllowAny]
    authentication_classes: list = []  # pre-auth: avoid SessionAuthentication CSRF (see SignupView)

    @extend_schema(
        request=inline_serializer("VerifyEmail", {"token": serializers.CharField()}),
        responses={200: OpenApiResponse(description="Email confirmed.")},
    )
    def post(self, request):
        user = consume_token(request.data.get("token", ""), EmailVerificationToken.Purpose.VERIFY_EMAIL)
        if user is None:
            raise ApiErrors.invalid_verification_link()
        if not user.email_verified_at:
            user.email_verified_at = timezone.now()
            user.save(update_fields=["email_verified_at"])
        return Response({"detail": "Email confirmed."})


class ResendVerificationView(APIView):
    permission_classes = [IsAuthenticated]
    throttle_scope = "password_reset"

    @extend_schema(request=None, responses={200: OpenApiResponse(description="Confirmation email sent.")})
    def post(self, request):
        if request.user.email_is_verified:
            return Response({"detail": "Your email is already confirmed."})
        send_verification_email(request.user)
        return Response({"detail": "Confirmation email sent."})


class PasswordResetRequestView(APIView):
    permission_classes = [AllowAny]
    authentication_classes: list = []  # pre-auth: avoid SessionAuthentication CSRF (see SignupView)
    throttle_scope = "password_reset"

    @extend_schema(
        request=PasswordResetRequestSerializer,
        responses={
            200: OpenApiResponse(description="Always the same answer, whether or not the account exists.")
        },
    )
    def post(self, request):
        serializer = PasswordResetRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = User.objects.filter(email=serializer.validated_data["email"].lower()).first()
        if user and user.is_active:
            send_password_reset(user)
        # Always the same answer, whether or not the address exists.
        return Response({"detail": "If that address has an account, a reset link is on its way."})


class PasswordResetConfirmView(APIView):
    permission_classes = [AllowAny]
    authentication_classes: list = []  # pre-auth: avoid SessionAuthentication CSRF (see SignupView)

    @extend_schema(
        request=PasswordResetConfirmSerializer,
        responses={200: OpenApiResponse(description="Password updated.")},
    )
    def post(self, request):
        serializer = PasswordResetConfirmSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = consume_token(
            serializer.validated_data["token"], EmailVerificationToken.Purpose.RESET_PASSWORD
        )
        if user is None:
            raise ApiErrors.invalid_reset_link()
        user.set_password(serializer.validated_data["new_password"])
        user.save(update_fields=["password"])
        audit.record("update", target=user, actor=user, target_label="Password reset")
        return Response({"detail": "Password updated. You can sign in now."})


class PasswordChangeView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        request=PasswordChangeSerializer, responses={200: OpenApiResponse(description="Password updated.")}
    )
    def post(self, request):
        serializer = PasswordChangeSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        request.user.set_password(serializer.validated_data["new_password"])
        request.user.save(update_fields=["password"])
        audit.record("update", target=request.user, actor=request.user, target_label="Password changed")
        return Response({"detail": "Password updated."})


# ---------------------------------------------------------------------------
# Phone sign-up and sign-in (US-001)
# ---------------------------------------------------------------------------

_PHONE_ERROR_STATUS = {
    "too_many_codes": status.HTTP_429_TOO_MANY_REQUESTS,
    "too_soon": status.HTTP_429_TOO_MANY_REQUESTS,
    "channel_unavailable": status.HTTP_400_BAD_REQUEST,
    "delivery_failed": status.HTTP_503_SERVICE_UNAVAILABLE,
    "account_inactive": status.HTTP_403_FORBIDDEN,
    "phone_taken": status.HTTP_409_CONFLICT,
}


def _phone_error(error: phone_auth.PhoneAuthError) -> Response:
    body = {"detail": str(error), "code": error.code}
    headers = {}
    if error.retry_at is not None:
        body["retry_at"] = error.retry_at.isoformat()
        wait = max(1, int((error.retry_at - timezone.now()).total_seconds()))
        headers["Retry-After"] = str(wait)
    return Response(
        body, status=_PHONE_ERROR_STATUS.get(error.code, status.HTTP_400_BAD_REQUEST), headers=headers
    )


# Not inside the request transaction: the code row must be committed before the
# SMS leaves, and a wrong guess must stay counted although the request fails.
@method_decorator(transaction.non_atomic_requests, name="dispatch")
class PhoneCodeRequestView(APIView):
    """Send a sign-in code on WhatsApp (or SMS, where it's set up); another can
    be asked for, on either, once the last has had a minute.
    The same call signs up a new number and signs in an existing one."""

    permission_classes = [AllowAny]
    authentication_classes: list = []
    throttle_scope = "phone_otp"

    @extend_schema(request=PhoneCodeRequestSerializer, responses={200: PhoneCodeSentSerializer})
    def post(self, request):
        serializer = PhoneCodeRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            sent = phone_auth.request_code(
                serializer.validated_data["phone"],
                channel=serializer.validated_data["channel"],
                ip=_client_ip(request),
            )
        except phone_auth.PhoneAuthError as error:
            return _phone_error(error)
        return Response(PhoneCodeSentSerializer(sent).data)


@method_decorator(transaction.non_atomic_requests, name="dispatch")
class PhoneCodeVerifyView(APIView):
    """Check the code. Signs in the number's account, or creates it once the
    terms are accepted (`terms_required` asks for them)."""

    permission_classes = [AllowAny]
    authentication_classes: list = []
    throttle_scope = "phone_verify"

    @extend_schema(request=PhoneVerifySerializer, responses={200: PhoneAuthResultSerializer})
    def post(self, request):
        serializer = PhoneVerifySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            result = phone_auth.verify_code(
                data["phone"],
                data["code"],
                accept_terms=data["accept_terms"],
                first_name=data["first_name"],
                last_name=data["last_name"],
            )
        except phone_auth.PhoneAuthError as error:
            return _phone_error(error)
        user = result.user
        User.objects.filter(pk=user.pk).update(last_login_ip=_client_ip(request))
        audit.record(
            "create" if result.created else "login",
            target=user,
            actor=user,
            target_label=f"Phone {'signup' if result.created else 'login'}: {user.identifier}",
        )
        payload = {"user": user, "tokens": issue_jwt(user), "created": result.created}
        return Response(
            PhoneAuthResultSerializer(payload).data,
            status=status.HTTP_201_CREATED if result.created else status.HTTP_200_OK,
        )


@method_decorator(transaction.non_atomic_requests, name="dispatch")
class AddPhoneView(APIView):
    """Add a verified phone number to the signed-in account (accounts made with
    an email before phone sign-in), or change it. Ask for the code with
    ``phone/code/`` first. With ``whatsapp_updates`` the account's updates go
    to the number on WhatsApp too."""

    permission_classes = [IsAuthenticated]
    throttle_scope = "phone_verify"

    @extend_schema(request=AddPhoneSerializer, responses={200: UserSerializer})
    def post(self, request):
        serializer = AddPhoneSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            user = phone_auth.add_to_account(request.user, data["phone"], data["code"])
        except phone_auth.PhoneAuthError as error:
            return _phone_error(error)
        audit.record(
            "phone_added", target=user, actor=user, metadata={"number": whatsapp.mask(user.phone_e164 or "")}
        )
        if data["whatsapp_updates"] and user.is_student:
            try:
                whatsapp.connect(user, user.phone_e164 or "")
            except whatsapp.InvalidNumber:
                pass  # The number is verified either way; WhatsApp can be turned on in settings.
        return Response(UserSerializer(user).data)


class MeView(APIView):
    """The signed-in user, plus whichever profile their role carries."""

    permission_classes = [IsAuthenticated]

    @extend_schema(responses={200: OpenApiResponse(description="User plus student or admin profile.")})
    def get(self, request):
        user = request.user
        data = {"user": UserSerializer(user).data}
        if user.is_student:
            data["student"] = StudentProfileSerializer(user.student_profile).data
        elif profile := getattr(user, "admin_profile", None):
            data["admin"] = AdminProfileSerializer(profile).data
        return Response(data)

    @extend_schema(request=UserSerializer, responses={200: UserSerializer})
    def patch(self, request):
        serializer = UserSerializer(request.user, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)


class StudentProfileView(APIView):
    """The student's own profile. Staff use the admin viewset instead."""

    permission_classes = [IsAuthenticated]

    @extend_schema(responses={200: StudentProfileSerializer})
    def get(self, request):
        return Response(StudentProfileSerializer(request.user.student_profile).data)

    @extend_schema(request=StudentProfileSerializer, responses={200: StudentProfileSerializer})
    def patch(self, request):
        serializer = StudentProfileSerializer(request.user.student_profile, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)


class AdminStudentViewSet(ModelViewSet):
    """Staff-facing student directory (plan §7.1)."""

    serializer_class = StudentProfileSerializer
    permission_classes = [HasAdminPermission]
    required_admin_permission = "can_manage_students"
    filterset_fields = ["stage", "has_platform_access", "assigned_counsellor", "source"]
    search_fields = ["user__email", "user__first_name", "user__last_name", "user__phone"]
    ordering_fields = ["created_at", "stage"]
    http_method_names = ["get", "patch", "post", "head", "options"]

    def get_queryset(self):
        return (
            StudentProfile.objects.select_related("user", "assigned_counsellor")
            .prefetch_related("applications")
            .order_by("-created_at")
        )

    @action(detail=True, methods=["post"], url_path="erase")
    def erase(self, request, pk=None):
        """NDPR erasure request. Irreversible, restricted, and audited."""
        from .services import erase_student

        profile = getattr(request.user, "admin_profile", None)
        if not (request.user.is_superuser or (profile and profile.has("can_export_data"))):
            raise ApiErrors.access_denied()

        reason = request.data.get("reason", "").strip()
        if not reason:
            raise ApiErrors.validation_failed({"reason": ["An erasure must record why it was carried out."]})
        result = erase_student(self.get_object(), user=request.user, reason=reason)
        return Response(result)


# ---------------------------------------------------------------------------
# Two-factor authentication
# ---------------------------------------------------------------------------


class MfaStatusView(APIView):
    """What this account's second factor looks like right now."""

    permission_classes = [IsAuthenticated]

    @extend_schema(responses={200: MfaStatusSerializer})
    def get(self, request):
        return Response(
            {
                "enabled": mfa.has_mfa(request.user),
                "required": mfa.is_required_for(request.user),
                "recovery_codes_remaining": mfa.unused_recovery_code_count(request.user),
            }
        )


class MfaEnrolView(APIView):
    """Step one: hand back a secret for the authenticator app.

    Nothing is switched on here. The device stays unconfirmed until the user
    proves they can generate a code from it, so a mistyped secret is caught now
    rather than at the next sign-in.
    """

    permission_classes = [IsAuthenticated]
    throttle_scope = "mfa"

    @extend_schema(request=None, responses={200: OpenApiResponse(description="Enrolment secret.")})
    def post(self, request):
        return Response(mfa.begin_enrolment(request.user))


class MfaConfirmView(APIView):
    """Step two: verify the first code, then return the recovery codes once."""

    permission_classes = [IsAuthenticated]
    throttle_scope = "mfa"

    @extend_schema(
        request=MfaCodeSerializer,
        responses={200: OpenApiResponse(description="Recovery codes, shown once.")},
    )
    def post(self, request):
        serializer = MfaCodeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        codes = mfa.confirm_enrolment(request.user, serializer.validated_data["code"])
        return Response({"recovery_codes": codes})


class MfaRecoveryCodesView(APIView):
    """Mint a fresh set, invalidating the old one. Requires a current code."""

    permission_classes = [IsAuthenticated]
    throttle_scope = "mfa"

    @extend_schema(request=MfaCodeSerializer, responses={200: OpenApiResponse(description="New codes.")})
    def post(self, request):
        serializer = MfaCodeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        if not mfa.has_mfa(request.user):
            raise ApiErrors.mfa_not_enabled()
        if not mfa.verify(request.user, serializer.validated_data["code"]):
            raise ApiErrors.mfa_code_invalid()
        return Response({"recovery_codes": mfa.regenerate_recovery_codes(request.user)})


class MfaDisableView(APIView):
    """Switch MFA off. Requires a current code, and staff may not."""

    permission_classes = [IsAuthenticated]
    throttle_scope = "mfa"

    @extend_schema(request=MfaCodeSerializer, responses={200: OpenApiResponse(description="Disabled.")})
    def post(self, request):
        serializer = MfaCodeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        if mfa.is_required_for(request.user):
            # Otherwise the requirement is advisory: anyone could turn it off
            # the moment it became inconvenient.
            raise ApiErrors.mfa_required_for_staff()
        if not mfa.has_mfa(request.user):
            raise ApiErrors.mfa_not_enabled()
        if not mfa.verify(request.user, serializer.validated_data["code"]):
            raise ApiErrors.mfa_code_invalid()

        mfa.disable(request.user)
        return Response({"detail": "Two-factor authentication is off."})
