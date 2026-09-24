"""The signed-in user, typed as one.

``request.user`` is ``User | AnonymousUser``. Behind ``IsAuthenticated`` it is
always a ``User``; this says so once, and fails closed if a view is ever
reached anonymously by mistake.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from rest_framework.exceptions import NotAuthenticated

if TYPE_CHECKING:
    from apps.accounts.models import User


def authenticated_user(request) -> User:
    user = request.user
    if not user.is_authenticated:
        raise NotAuthenticated()
    return user


def request_dict(request) -> dict:
    """``request.data`` when it's an object, else empty: a JSON list body has no keys."""
    return request.data if isinstance(request.data, dict) else {}
