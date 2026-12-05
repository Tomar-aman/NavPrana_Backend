"""
Guest checkout sessions only see what they created.

A guest account is reused when the same email checks out again, but typing an
email is not proof of identity. So the token guest checkout hands out carries
a ``guest_since`` claim, and order and address reads made with it are limited
to rows created after that moment. Past orders, addresses and invoices of the
guest stay private until the owner signs in properly (password or OTP).
"""

from datetime import datetime, timezone as dt_timezone

GUEST_SINCE_CLAIM = 'guest_since'


def guest_since(request):
    """The moment this guest session began, or None for a normal sign-in."""
    token = getattr(request, 'auth', None)
    if token is None:
        return None
    try:
        value = token.get(GUEST_SINCE_CLAIM)
    except AttributeError:
        return None
    if not value:
        return None
    # A little slack: the address saved in the same request predates the token.
    return datetime.fromtimestamp(int(value) - 60, tz=dt_timezone.utc)


def scope_to_guest_session(request, queryset, field='created_at'):
    since = guest_since(request)
    if since is None:
        return queryset
    return queryset.filter(**{f'{field}__gte': since})
