import json

from django.conf import settings
from django.http import JsonResponse

from hr_app_backend.utils.errors import AppError, AuthenticationError, error_payload

# Session token lives in an httpOnly cookie so it can't be read by JavaScript
# (mitigates XSS-driven token theft). The Authorization header fallback below
# exists only for non-browser API clients (scripts, Postman, etc).
SESSION_COOKIE_NAME = 'session_token'
SESSION_COOKIE_MAX_AGE = 7 * 24 * 60 * 60  # keep in sync with sessions.SESSION_EXPIRY_SECONDS


def load_json(request):
    if not request.body:
        return {}
    try:
        return json.loads(request.body.decode('utf-8'))
    except json.JSONDecodeError as exc:
        raise AppError('Request body must be valid JSON.') from exc


def token_from_request(request):
    cookie_token = request.COOKIES.get(SESSION_COOKIE_NAME, '')
    if cookie_token:
        return cookie_token
    header = request.headers.get('Authorization', '')
    if header.startswith('Bearer '):
        return header.removeprefix('Bearer ').strip()
    return ''


def require_user(request):
    """The signed-in user for this request, or a 401. Every authenticated view goes through here."""
    from ..services import get_user_by_token  # lazy: services import this module's siblings

    user = get_user_by_token(token_from_request(request))
    if user is None:
        raise AuthenticationError('Authentication credentials were not provided or are invalid.')
    return user


def set_session_cookie(response, token):
    response.set_cookie(
        SESSION_COOKIE_NAME,
        token,
        max_age=SESSION_COOKIE_MAX_AGE,
        httponly=True,
        secure=not settings.DEBUG,
        samesite='Lax',
        path='/',
    )


def clear_session_cookie(response):
    response.delete_cookie(SESSION_COOKIE_NAME, path='/')


def session_json_response(session_payload, status=200):
    """Build a JsonResponse for an auth_response()-style {'token', 'user'}
    payload: the token goes into the httpOnly cookie, never the JSON body."""
    data = dict(session_payload)
    token = data.pop('token', None)
    response = JsonResponse({'success': True, 'data': data}, status=status)
    if token:
        set_session_cookie(response, token)
    return response


def error_response(error):
    body = error_payload(error)
    return JsonResponse(body, status=body['statusCode'])
