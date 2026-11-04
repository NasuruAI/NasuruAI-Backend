import logging
from unittest.mock import patch

import pytest
from django.db import IntegrityError
from rest_framework.exceptions import (
    APIException,
    AuthenticationFailed,
    MethodNotAllowed,
    NotFound,
    PermissionDenied,
    ValidationError,
)

from apps.accounts.serializers import LoginSerializer
from apps.core.errors import ApiErrors, ErrorCode
from apps.core.exceptions import exception_handler


def test_catalog_error_returns_status_message_and_stable_code():
    response = exception_handler(ApiErrors.invalid_credentials(), {})

    assert response.status_code == 401
    assert response.data == {
        "detail": "Invalid email or password.",
        "code": ErrorCode.INVALID_CREDENTIALS.value,
    }


def test_login_serializer_raises_the_catalogued_invalid_credentials_error():
    with (
        patch("apps.accounts.serializers.authenticate", return_value=None),
        patch("apps.core.audit.record"),
    ):
        serializer = LoginSerializer(
            data={"email": "student@example.com", "password": "wrong-password"},
            context={"request": None},
        )
        with pytest.raises(APIException) as raised:
            serializer.is_valid(raise_exception=True)

    assert raised.value.status_code == 401
    assert raised.value.error_code is ErrorCode.INVALID_CREDENTIALS


def test_catalog_details_keep_the_frontend_field_error_shape():
    response = exception_handler(ApiErrors.validation_failed({"reason": ["A reason is required."]}), {})

    assert response.status_code == 400
    assert response.data == {
        "detail": "Request validation failed.",
        "reason": ["A reason is required."],
        "code": ErrorCode.VALIDATION_FAILED.value,
    }


@pytest.mark.parametrize(
    ("exception", "expected_status", "expected_code"),
    [
        (ValidationError({"email": ["Enter a valid email address."]}), 400, ErrorCode.VALIDATION_FAILED),
        (AuthenticationFailed(), 401, ErrorCode.UNAUTHORIZED),
        (PermissionDenied(), 403, ErrorCode.FORBIDDEN),
        (NotFound(), 404, ErrorCode.NOT_FOUND),
    ],
)
def test_framework_errors_are_given_a_stable_code(exception, expected_status, expected_code):
    response = exception_handler(exception, {})

    assert response.status_code == expected_status
    assert response.data["code"] == expected_code.value


def test_unexpected_error_is_logged_and_returns_a_safe_500(caplog):
    exception = RuntimeError("private database connection detail")

    with caplog.at_level(logging.ERROR, logger="apps.core.exceptions"):
        response = exception_handler(exception, {})

    assert response.status_code == 500
    assert response.data == {
        "detail": "An unexpected error occurred.",
        "code": ErrorCode.INTERNAL_ERROR.value,
    }
    assert "private database connection detail" in caplog.text


def test_duplicate_database_constraint_becomes_a_safe_conflict(caplog):
    exception = IntegrityError("private constraint detail")
    cause = Exception("private constraint detail")
    cause.sqlstate = "23505"
    exception.__cause__ = cause

    with caplog.at_level(logging.WARNING, logger="apps.core.exceptions"):
        response = exception_handler(exception, {})

    assert response.status_code == 409
    assert response.data == {
        "detail": "A record with these details already exists.",
        "code": ErrorCode.DUPLICATE_RECORD.value,
    }
    assert "private constraint detail" not in response.data["detail"]


def test_method_not_allowed_includes_supported_methods():
    class View:
        allowed_methods = ["POST", "GET"]

    class Request:
        method = "DELETE"

    response = exception_handler(MethodNotAllowed("DELETE"), {"view": View(), "request": Request()})

    assert response.status_code == 405
    assert response.data == {
        "detail": "DELETE is not supported for this endpoint.",
        "supported": "GET, POST",
        "code": ErrorCode.METHOD_NOT_ALLOWED.value,
    }
