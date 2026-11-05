"""Map API exceptions to stable response codes without exposing server details."""

import logging
from typing import Any

from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
from django.db import DataError, IntegrityError
from django.http import Http404
from rest_framework import status
from rest_framework.exceptions import (
    APIException,
    AuthenticationFailed,
    MethodNotAllowed,
    NotAuthenticated,
    NotFound,
    ParseError,
    PermissionDenied,
    Throttled,
    UnsupportedMediaType,
    ValidationError,
)
from rest_framework.response import Response
from rest_framework.views import exception_handler as drf_exception_handler

from apps.core.errors import ApiErrors, ApiException, ErrorCode

logger = logging.getLogger(__name__)


def _catalog_error(exc: Exception, context: dict[str, Any]) -> ApiException | None:
    if isinstance(exc, ApiException):
        return exc
    if isinstance(exc, ValidationError | ParseError):
        return ApiErrors.validation_failed()
    if isinstance(exc, AuthenticationFailed | NotAuthenticated):
        return ApiErrors.unauthenticated()
    if isinstance(exc, (PermissionDenied, DjangoPermissionDenied)):
        # A permission may declare a more specific code on its detail (e.g.
        # HasPlatformAccess -> "access_fee_required", which the frontend routes
        # to checkout on); surface it instead of the generic forbidden code.
        code = getattr(getattr(exc, "detail", None), "code", None)
        if code == ErrorCode.ACCESS_FEE_REQUIRED.value:
            return ApiErrors.access_fee_required()
        return ApiErrors.access_denied()
    if isinstance(exc, (NotFound, Http404)):
        return ApiErrors.not_found()
    if isinstance(exc, MethodNotAllowed):
        supported = getattr(context.get("view"), "allowed_methods", ())
        method = getattr(context.get("request"), "method", "unknown")
        return ApiErrors.method_not_allowed(method, supported)
    if isinstance(exc, UnsupportedMediaType):
        media_type = getattr(context.get("request"), "content_type", "unknown")
        return ApiErrors.unsupported_media_type(media_type)
    if isinstance(exc, Throttled):
        return ApiErrors.rate_limited()
    if isinstance(exc, (IntegrityError, DataError)):
        cause = exc.__cause__
        sqlstate = getattr(cause, "sqlstate", None)
        if sqlstate == "23505":
            logger.warning("Database constraint %s rejected an API request", sqlstate)
            return ApiErrors.duplicate_record()
        if sqlstate in {"23514", "22001", "22003"}:
            logger.warning("Database constraint %s rejected an API request", sqlstate)
            return ApiErrors.value_not_allowed()
        if sqlstate == "23503":
            logger.warning("Database constraint %s rejected an API request", sqlstate)
            return ApiErrors.referenced_record_missing()
    if isinstance(exc, APIException):
        return ApiException(
            status_code=exc.status_code,
            code=ErrorCode.REQUEST_FAILED,
            message=str(exc.detail),
        )
    return None


def exception_handler(exc: Exception, context: dict[str, Any]) -> Response:
    """Keep the DRF detail/field-error contract and add a stable machine code."""
    error = _catalog_error(exc, context)
    response = drf_exception_handler(exc, context)
    if response is None:
        if error is not None:
            response_data: dict[str, object] = {
                "detail": error.message,
                "code": error.error_code.value,
                **{key: value for key, value in error.details.items() if key not in {"detail", "code"}},
            }
            return Response(response_data, status=error.status_code)

        request = context.get("request")
        route = getattr(getattr(request, "resolver_match", None), "route", "unknown")
        logger.error(
            "Unhandled API request failure for route %s",
            route,
            exc_info=(type(exc), exc, exc.__traceback__),
        )
        error = ApiErrors.internal_error()
        response = Response(
            {"detail": error.message, "code": error.error_code.value},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )
        return response

    if not isinstance(response.data, dict):
        response.data = {"detail": str(response.data)}

    if error is not None:
        if isinstance(exc, ApiException) or set(response.data) <= {"detail", "code"}:
            response.data["detail"] = error.message
        for key, value in error.details.items():
            if key not in {"detail", "code"}:
                response.data.setdefault(key, value)

    response.data["code"] = (error.error_code if error else ErrorCode.REQUEST_FAILED).value
    return response
