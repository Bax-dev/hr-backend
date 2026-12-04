from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from hr_app_backend.authentication.serializers import parse_json_body
from hr_app_backend.authentication.views.helpers import error_response, require_user
from hr_app_backend.utils.errors import AppError

from ..serializers import (
    serialize_attendance_policy,
    serialize_company_profile,
    serialize_security_settings,
)
from ..services import (
    get_settings,
    update_attendance_policy,
    update_company_profile,
    update_security_settings,
)



@csrf_exempt
@require_http_methods(['GET', 'PUT', 'PATCH'])
def company_view(request):
    try:
        user = require_user(request)
        if request.method == 'GET':
            organization, settings = get_settings(user)
        else:
            organization, settings = update_company_profile(user, parse_json_body(request))
        return JsonResponse(
            {'success': True, 'data': {'company': serialize_company_profile(organization, settings)}}
        )
    except AppError as exc:
        return error_response(exc)


@csrf_exempt
@require_http_methods(['GET', 'PUT', 'PATCH'])
def attendance_policy_view(request):
    try:
        user = require_user(request)
        if request.method == 'GET':
            _, settings = get_settings(user)
        else:
            settings = update_attendance_policy(user, parse_json_body(request))
        return JsonResponse(
            {'success': True, 'data': {'policy': serialize_attendance_policy(settings)}}
        )
    except AppError as exc:
        return error_response(exc)


@csrf_exempt
@require_http_methods(['GET', 'PUT', 'PATCH'])
def security_view(request):
    try:
        user = require_user(request)
        if request.method == 'GET':
            _, settings = get_settings(user)
        else:
            settings = update_security_settings(user, parse_json_body(request))
        return JsonResponse(
            {'success': True, 'data': {'security': serialize_security_settings(settings)}}
        )
    except AppError as exc:
        return error_response(exc)
