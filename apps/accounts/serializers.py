from django.contrib.auth import authenticate
from django.contrib.auth.password_validation import validate_password
from django.db import transaction
from django.utils import timezone
from rest_framework import serializers

from apps.core.errors import ApiErrors
from apps.referrals.services import get_or_create_code_for, record_signup, resolve_code

from .consent import CURRENT_PRIVACY_VERSION, CURRENT_TERMS_VERSION
from .models import AdminProfile, StudentProfile, User


class UserSerializer(serializers.ModelSerializer):
    full_name = serializers.CharField(source="get_full_name", read_only=True)

    class Meta:
        model = User
        fields: tuple[str, ...] = (
            "id",
            "email",
            "first_name",
            "last_name",
            "full_name",
            "phone",
            "phone_e164",
            "phone_verified_at",
            "role",
            "email_verified_at",
        )
        read_only_fields = ("id", "email", "phone_e164", "phone_verified_at", "role", "email_verified_at")


class StudentProfileSerializer(serializers.ModelSerializer):
    user = UserSerializer(read_only=True)
    stage_display = serializers.CharField(source="get_stage_display", read_only=True)
    referral_code = serializers.SerializerMethodField()

    class Meta:
        model = StudentProfile
        fields: tuple[str, ...] = (
            "id",
            "user",
            "date_of_birth",
            "nationality",
            "country_of_residence",
            "state_of_residence",
            "whatsapp",
            "stage",
            "stage_display",
            "has_platform_access",
            "access_granted_at",
            "source",
            "referral_code",
        )
        # Access is granted by a confirmed payment webhook, never by a PATCH.
        read_only_fields = ("id", "stage", "has_platform_access", "access_granted_at", "source")

    def get_referral_code(self, obj) -> str:
        return get_or_create_code_for(obj).code


class AdminProfileSerializer(serializers.ModelSerializer):
    user = UserSerializer(read_only=True)

    class Meta:
        model = AdminProfile
        fields: tuple[str, ...] = ("id", "user", "job_title", *AdminProfile.PERMISSION_FIELDS)


class SignupSerializer(serializers.Serializer):
    email = serializers.EmailField()
    password = serializers.CharField(write_only=True, min_length=10)
    first_name = serializers.CharField(max_length=100)
    last_name = serializers.CharField(max_length=100)
    phone = serializers.CharField(max_length=20, required=False, allow_blank=True)
    referral_code = serializers.CharField(max_length=20, required=False, allow_blank=True)
    accept_terms = serializers.BooleanField()
    marketing_opt_in = serializers.BooleanField(required=False, default=False)
    # Optional client-side signal used only to flag suspicious referral clusters.
    device_fingerprint = serializers.CharField(max_length=128, required=False, allow_blank=True)

    def validate_email(self, value: str) -> str:
        value = value.strip().lower()
        if User.objects.filter(email=value).exists():
            # Deliberately the same wording the login form uses for a wrong
            # password, so this endpoint is not an account-enumeration oracle.
            raise serializers.ValidationError("This email address cannot be used to register.")
        return value

    def validate_password(self, value: str) -> str:
        validate_password(value)
        return value

    def validate_accept_terms(self, value: bool) -> bool:
        if not value:
            raise serializers.ValidationError("You must accept the terms and privacy policy.")
        return value

    def validate_referral_code(self, value: str) -> str:
        # An unknown code is ignored rather than rejected — a typo must never
        # block someone from signing up.
        return value.strip().upper()

    @transaction.atomic
    def create(self, validated):
        now = timezone.now()
        user = User.objects.create_user(
            email=validated["email"],
            password=validated["password"],
            first_name=validated["first_name"],
            last_name=validated["last_name"],
            phone=validated.get("phone", ""),
            marketing_opt_in=validated.get("marketing_opt_in", False),
            accepted_terms_at=now,
            accepted_terms_version=CURRENT_TERMS_VERSION,
            accepted_privacy_at=now,
            accepted_privacy_version=CURRENT_PRIVACY_VERSION,
        )
        student = StudentProfile.objects.get(user=user)

        if code := resolve_code(validated.get("referral_code", "")):
            request = self.context.get("request")
            record_signup(
                student,
                code,
                ip=_client_ip(request) if request else None,
                fingerprint=validated.get("device_fingerprint", ""),
            )
        return user


def _client_ip(request):
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    return forwarded.split(",")[0].strip() if forwarded else request.META.get("REMOTE_ADDR")


class LoginSerializer(serializers.Serializer):
    email = serializers.EmailField()
    password = serializers.CharField(write_only=True)
    # Optional so the first request can be email + password alone; the view
    # answers with mfa_required and the client asks again with a code.
    otp = serializers.CharField(required=False, allow_blank=True, write_only=True)

    def validate(self, attrs):
        user = authenticate(
            request=self.context.get("request"),
            username=attrs["email"].strip().lower(),
            password=attrs["password"],
        )
        if user is None:
            from apps.core import audit

            audit.record("login_failed", target_label=attrs["email"][:255])
            raise ApiErrors.invalid_credentials()
        if not user.is_active:
            raise ApiErrors.invalid_credentials()
        attrs["user"] = user
        return attrs


class PasswordChangeSerializer(serializers.Serializer):
    current_password = serializers.CharField(write_only=True)
    new_password = serializers.CharField(write_only=True, min_length=10)

    def validate_current_password(self, value):
        if not self.context["request"].user.check_password(value):
            raise serializers.ValidationError("Your current password is incorrect.")
        return value

    def validate_new_password(self, value):
        validate_password(value, self.context["request"].user)
        return value


class PasswordResetRequestSerializer(serializers.Serializer):
    email = serializers.EmailField()


class PasswordResetConfirmSerializer(serializers.Serializer):
    token = serializers.CharField()
    new_password = serializers.CharField(write_only=True, min_length=10)

    def validate_new_password(self, value):
        validate_password(value)
        return value


# --- Two-factor authentication ---------------------------------------------


class MfaCodeSerializer(serializers.Serializer):
    """A 6-digit authenticator code, or a recovery code."""

    code = serializers.CharField(max_length=20)


class MfaStatusSerializer(serializers.Serializer):
    enabled = serializers.BooleanField()
    required = serializers.BooleanField()  # type: ignore[assignment]  # an API field named 'required'
    recovery_codes_remaining = serializers.IntegerField()


# ---------------------------------------------------------------------------
# Phone sign-up and sign-in (US-001)
# ---------------------------------------------------------------------------


class PhoneCodeRequestSerializer(serializers.Serializer):
    phone = serializers.CharField(max_length=32)
    channel = serializers.ChoiceField(
        choices=["whatsapp", "sms"],
        required=False,
        allow_blank=True,
        default="",
        help_text="Leave blank for the first choice (WhatsApp when it's available).",
    )


class PhoneCodeSentSerializer(serializers.Serializer):
    channel = serializers.CharField()
    expires_at = serializers.DateTimeField()
    resend_available_at = serializers.DateTimeField(
        help_text="When the client may ask for a new code, on any channel in `channels`."
    )
    channels = serializers.ListField(
        child=serializers.CharField(), help_text="The channels that can deliver a code, first choice first."
    )
    whatsapp_available_at = serializers.DateTimeField(
        help_text="Deprecated: the same as `resend_available_at`."
    )


class AddPhoneSerializer(serializers.Serializer):
    phone = serializers.CharField(max_length=32)
    code = serializers.CharField(max_length=6, min_length=6)
    whatsapp_updates = serializers.BooleanField(
        required=False, default=False, help_text="Also send the account's updates to this number on WhatsApp."
    )


class PhoneVerifySerializer(serializers.Serializer):
    phone = serializers.CharField(max_length=32)
    code = serializers.CharField(max_length=6, min_length=6)
    # Only needed when the number has no account yet; the API answers
    # `terms_required` and the client asks again with it.
    accept_terms = serializers.BooleanField(required=False, default=False)
    first_name = serializers.CharField(max_length=100, required=False, allow_blank=True, default="")
    last_name = serializers.CharField(max_length=100, required=False, allow_blank=True, default="")


class TokenPairSerializer(serializers.Serializer):
    access = serializers.CharField()
    refresh = serializers.CharField()


class PhoneAuthResultSerializer(serializers.Serializer):
    user = UserSerializer()
    tokens = TokenPairSerializer()
    created = serializers.BooleanField(help_text="True when this verification created the account.")
