"""Named API errors shared by application code and the global exception handler."""

from collections.abc import Mapping, Sequence
from enum import StrEnum

from rest_framework import status
from rest_framework.exceptions import APIException


class ErrorCode(StrEnum):
    VALIDATION_FAILED = "validation_failed"
    FORBIDDEN = "forbidden"
    ACCESS_FEE_REQUIRED = "access_fee_required"
    UNAUTHORIZED = "unauthorized"
    INTERNAL_ERROR = "internal_error"
    NOT_FOUND = "not_found"
    METHOD_NOT_ALLOWED = "method_not_allowed"
    UNSUPPORTED_MEDIA_TYPE = "unsupported_media_type"
    RATE_LIMITED = "rate_limited"
    REQUEST_FAILED = "request_failed"
    DUPLICATE_RECORD = "duplicate_record"

    INVALID_CREDENTIALS = "invalid_credentials"
    MFA_REQUIRED = "mfa_required"
    MFA_INVALID = "mfa_invalid"
    MFA_CODE_INVALID = "mfa_code_invalid"
    MFA_ALREADY_ENABLED = "mfa_already_enabled"
    MFA_SETUP_REQUIRED = "mfa_setup_required"
    MFA_NOT_ENABLED = "mfa_not_enabled"
    MFA_REQUIRED_FOR_STAFF = "mfa_required_for_staff"
    INVALID_VERIFICATION_LINK = "invalid_verification_link"
    INVALID_RESET_LINK = "invalid_reset_link"


class ApiException(APIException):
    """A safe, named API error; status, code, message, and details live together."""

    def __init__(
        self,
        *,
        status_code: int,
        code: ErrorCode,
        message: str,
        details: Mapping[str, object] | None = None,
    ) -> None:
        self.error_code = code
        self.message = message
        self.details = dict(details or {})
        self.status_code = status_code
        super().__init__(detail=message, code=code.value)


class ApiErrors:
    """Single catalog of errors application code may raise."""

    @staticmethod
    def validation_failed(details: Mapping[str, object] | None = None) -> ApiException:
        return ApiException(
            status_code=status.HTTP_400_BAD_REQUEST,
            code=ErrorCode.VALIDATION_FAILED,
            message="Request validation failed.",
            details=details,
        )

    @staticmethod
    def access_denied() -> ApiException:
        return ApiException(
            status_code=status.HTTP_403_FORBIDDEN,
            code=ErrorCode.FORBIDDEN,
            message="You do not have permission to perform this action.",
        )

    @staticmethod
    def access_fee_required() -> ApiException:
        return ApiException(
            status_code=status.HTTP_403_FORBIDDEN,
            code=ErrorCode.ACCESS_FEE_REQUIRED,
            message="Your platform access is not active yet.",
        )

    @staticmethod
    def unauthenticated() -> ApiException:
        return ApiException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code=ErrorCode.UNAUTHORIZED,
            message="A valid access token is required.",
        )

    @staticmethod
    def internal_error() -> ApiException:
        return ApiException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            code=ErrorCode.INTERNAL_ERROR,
            message="An unexpected error occurred.",
        )

    @staticmethod
    def not_found() -> ApiException:
        return ApiException(
            status_code=status.HTTP_404_NOT_FOUND,
            code=ErrorCode.NOT_FOUND,
            message="The requested resource was not found.",
        )

    @staticmethod
    def method_not_allowed(method: str, supported: Sequence[str]) -> ApiException:
        return ApiException(
            status_code=status.HTTP_405_METHOD_NOT_ALLOWED,
            code=ErrorCode.METHOD_NOT_ALLOWED,
            message=f"{method} is not supported for this endpoint.",
            details={"supported": ", ".join(sorted(supported))},
        )

    @staticmethod
    def unsupported_media_type(media_type: str) -> ApiException:
        return ApiException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            code=ErrorCode.UNSUPPORTED_MEDIA_TYPE,
            message=f"The media type {media_type} is not supported.",
        )

    @staticmethod
    def rate_limited() -> ApiException:
        return ApiException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            code=ErrorCode.RATE_LIMITED,
            message="Too many requests. Please try again later.",
        )

    @staticmethod
    def duplicate_record() -> ApiException:
        return ApiException(
            status_code=status.HTTP_409_CONFLICT,
            code=ErrorCode.DUPLICATE_RECORD,
            message="A record with these details already exists.",
        )

    @staticmethod
    def value_not_allowed() -> ApiException:
        return ApiErrors.validation_failed({"body": ["A value is too long or not allowed."]})

    @staticmethod
    def referenced_record_missing() -> ApiException:
        return ApiErrors.validation_failed({"body": ["A referenced record does not exist."]})

    @staticmethod
    def invalid_credentials() -> ApiException:
        return ApiException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code=ErrorCode.INVALID_CREDENTIALS,
            message="Invalid email or password.",
        )

    @staticmethod
    def mfa_required() -> ApiException:
        return ApiException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code=ErrorCode.MFA_REQUIRED,
            message="Enter the code from your authenticator app.",
        )

    @staticmethod
    def mfa_invalid() -> ApiException:
        return ApiException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code=ErrorCode.MFA_INVALID,
            message="That code is not right or has already been used.",
        )

    @staticmethod
    def mfa_code_invalid() -> ApiException:
        return ApiException(
            status_code=status.HTTP_400_BAD_REQUEST,
            code=ErrorCode.MFA_CODE_INVALID,
            message="That code is not right. Check your authenticator app and try again.",
        )

    @staticmethod
    def mfa_already_enabled() -> ApiException:
        return ApiException(
            status_code=status.HTTP_409_CONFLICT,
            code=ErrorCode.MFA_ALREADY_ENABLED,
            message="Two-factor authentication is already switched on for this account.",
        )

    @staticmethod
    def mfa_setup_required() -> ApiException:
        return ApiException(
            status_code=status.HTTP_409_CONFLICT,
            code=ErrorCode.MFA_SETUP_REQUIRED,
            message="Start setting up two-factor authentication first.",
        )

    @staticmethod
    def mfa_not_enabled() -> ApiException:
        return ApiException(
            status_code=status.HTTP_400_BAD_REQUEST,
            code=ErrorCode.MFA_NOT_ENABLED,
            message="Two-factor authentication is not switched on.",
        )

    @staticmethod
    def mfa_required_for_staff() -> ApiException:
        return ApiException(
            status_code=status.HTTP_403_FORBIDDEN,
            code=ErrorCode.MFA_REQUIRED_FOR_STAFF,
            message="Staff accounts must keep two-factor authentication switched on.",
        )

    @staticmethod
    def invalid_verification_link() -> ApiException:
        return ApiException(
            status_code=status.HTTP_400_BAD_REQUEST,
            code=ErrorCode.INVALID_VERIFICATION_LINK,
            message="This link is invalid or has expired.",
        )

    @staticmethod
    def invalid_reset_link() -> ApiException:
        return ApiException(
            status_code=status.HTTP_400_BAD_REQUEST,
            code=ErrorCode.INVALID_RESET_LINK,
            message="This link is invalid or has expired.",
        )
