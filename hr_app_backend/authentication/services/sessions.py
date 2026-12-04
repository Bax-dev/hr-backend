"""Bearer-token sessions.

Each sign-in creates a ``UserSession`` row. The client holds an opaque random token; only
its sha256 is stored, so a database leak does not leak usable tokens. Revoking a row
(logout, "sign out other devices", password change/reset, MFA disabled) ends that token on
its next request.
"""

import hashlib
import secrets
from datetime import timedelta

from django.utils import timezone

from ..models import Organization, UserSession
from ..serializers import serialize_user
from .devices import client_info


SESSION_EXPIRY_SECONDS = 7 * 24 * 60 * 60
SESSION_LIFETIME = timedelta(seconds=SESSION_EXPIRY_SECONDS)
TOUCH_EVERY = timedelta(minutes=1)


def hash_token(token):
    return hashlib.sha256(str(token).encode('utf-8')).hexdigest()


def create_session(user, request=None):
    token = secrets.token_urlsafe(32)
    UserSession.objects.create(
        user=user,
        token_hash=hash_token(token),
        expires_at=timezone.now() + SESSION_LIFETIME,
        **client_info(request),
    )
    return token


def _session_queryset():
    return UserSession.objects.select_related('user__profile__organization')


def get_session_by_token(token):
    """The live session for ``token``, or None. Refreshes ``last_active_at`` at most once a minute."""
    if not token:
        return None
    session = _session_queryset().filter(token_hash=hash_token(token)).first()
    if session is None:
        return None
    now = timezone.now()
    if session.revoked_at is not None or session.expires_at <= now:
        return None
    if not session.user.is_active:
        revoke_all_sessions(session.user, UserSession.REVOKED_DISABLED)
        return None
    profile = getattr(session.user, 'profile', None)
    organization = getattr(profile, 'organization', None) if profile else None
    if organization is not None and organization.status == Organization.STATUS_SUSPENDED:
        # Suspension is checked here too, not only at sign-in, so it takes effect at once.
        return None
    if now - session.last_active_at >= TOUCH_EVERY:
        # Conditional update so concurrent requests write at most once per minute.
        UserSession.objects.filter(pk=session.pk, last_active_at__lte=now - TOUCH_EVERY).update(last_active_at=now)
        session.last_active_at = now
    return session


def get_user_by_token(token):
    session = get_session_by_token(token)
    if session is None:
        return None
    user = session.user
    # Lets views find the session that authenticated this request (e.g. "this device").
    user.auth_session = session
    return user


def current_session_id(user):
    session = getattr(user, 'auth_session', None)
    return session.pk if session is not None else None


def destroy_session(token):
    if not token:
        return
    UserSession.objects.filter(token_hash=hash_token(token), revoked_at__isnull=True).update(
        revoked_at=timezone.now(), revoked_reason=UserSession.REVOKED_LOGOUT
    )


def active_sessions(user):
    return UserSession.objects.filter(user=user, revoked_at__isnull=True, expires_at__gt=timezone.now())


def revoke_all_sessions(user, reason, *, except_session_id=None):
    sessions = active_sessions(user)
    if except_session_id is not None:
        sessions = sessions.exclude(pk=except_session_id)
    return sessions.update(revoked_at=timezone.now(), revoked_reason=reason)


def destroy_all_sessions_for_user(user_id, reason=UserSession.REVOKED_DISABLED):
    """Revoke every session for a user (account deleted/deactivated)."""
    return UserSession.objects.filter(user_id=user_id, revoked_at__isnull=True).update(
        revoked_at=timezone.now(), revoked_reason=reason
    )


def revoke_session(user, session_id, reason=UserSession.REVOKED_BY_USER):
    return active_sessions(user).filter(pk=session_id).update(revoked_at=timezone.now(), revoked_reason=reason)


def serialize_session(session, current_id=None):
    return {
        'id': str(session.pk),
        'device': session.device,
        'browser': session.browser,
        'ip_address': session.ip_address,
        'created_at': session.created_at.isoformat(),
        'last_active_at': session.last_active_at.isoformat(),
        'expires_at': session.expires_at.isoformat(),
        'current': current_id is not None and session.pk == current_id,
    }


def auth_response(user, request=None):
    token = create_session(user, request)
    return {
        'token': token,
        'user': serialize_user(user),
    }
