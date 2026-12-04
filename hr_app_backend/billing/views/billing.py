import hashlib
import hmac
import json
import logging

from django.conf import settings
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from hr_app_backend.authentication.views.helpers import error_response, load_json, require_user, set_session_cookie
from hr_app_backend.utils.errors import AppError, ConflictError, ValidationError
from hr_app_backend.utils.idempotency import idempotent
from hr_app_backend.utils.throttles import throttle_view

from ..serializers import initialize_subscription_payload, serialize_subscription, verify_subscription_payload
from ..services import (
    initialize_paid_signup_checkout,
    initialize_subscription_payment,
    verify_paid_signup_checkout,
    verify_subscription_payment,
)
from ..models import Subscription
from ..services.billing import activate_subscription, public_provider_response
from ..services.signup_checkout import SIGNUP_IN_PROGRESS, complete_paid_signup


logger = logging.getLogger(__name__)


@csrf_exempt
@require_POST
@throttle_view('billing:initialize', '20/min')
# A retried checkout must not open a second payment session. Flip this to
# required=True once every client is known to send the header — doing so now
# would reject in-flight builds that predate it.
@idempotent('billing:initialize')
def initialize_subscription_payment_view(request):
    try:
        user = require_user(request)
        payload = initialize_subscription_payload(load_json(request))
        subscription = initialize_subscription_payment(user, payload)
        return JsonResponse(
            {
                'success': True,
                'data': {
                    'subscription': serialize_subscription(subscription),
                    'checkout_url': subscription.payment_url,
                    'access_code': subscription.access_code,
                },
            },
            status=201,
        )
    except AppError as exc:
        return error_response(exc)


@csrf_exempt
@require_POST
@throttle_view('billing:verify', '30/min')
@idempotent('billing:verify')
def verify_subscription_payment_view(request):
    try:
        user = require_user(request)
        payload = verify_subscription_payload(load_json(request))
        subscription, provider_response, paid = verify_subscription_payment(user, payload)
        return JsonResponse(
            {
                'success': True,
                'data': {
                    'subscription': serialize_subscription(subscription),
                    'payment_verified': paid,
                    'provider_response': provider_response,
                },
            }
        )
    except AppError as exc:
        return error_response(exc)


@csrf_exempt
@require_POST
@throttle_view('billing:signup-initialize', '10/min')
def initialize_paid_signup_checkout_view(request):
    try:
        result = initialize_paid_signup_checkout(load_json(request))
        return JsonResponse({'success': True, 'data': result}, status=201)
    except AppError as exc:
        return error_response(exc)


@csrf_exempt
@require_POST
@throttle_view('billing:signup-verify', '20/min')
def verify_paid_signup_checkout_view(request):
    try:
        reference = str(load_json(request).get('reference') or '').strip()
        if not reference:
            raise ValidationError('Reference is required.')
        subscription, session, provider_response = verify_paid_signup_checkout(reference, request)
        # A session payload carries the token for the httpOnly cookie; an MFA challenge
        # (not reachable for a brand-new signup, but handled anyway) carries none. No
        # session at all means the webhook finished the signup first: the client sends
        # the customer to sign in.
        session = dict(session) if session is not None else None
        token = session.pop('token', None) if session is not None else None
        response = JsonResponse({
            'success': True,
            'data': {
                'subscription': serialize_subscription(subscription),
                'payment_verified': True,
                'session': session,
                'provider_response': public_provider_response(provider_response),
            },
        })
        if token:
            set_session_cookie(response, token)
        return response
    except AppError as exc:
        return error_response(exc)


@csrf_exempt
@require_POST
def paystack_webhook_view(request):
    """Paystack calls this when a charge succeeds, even if the customer never returns to our site."""
    signature = request.headers.get('X-Paystack-Signature', '')
    expected = hmac.new(settings.PAYSTACK_SECRET_KEY.encode(), request.body, hashlib.sha512).hexdigest()
    if not settings.PAYSTACK_SECRET_KEY or not hmac.compare_digest(signature, expected):
        return JsonResponse({'success': False}, status=400)
    try:
        event = json.loads(request.body)
    except ValueError:
        return JsonResponse({'success': False}, status=400)
    reference = str((event.get('data') or {}).get('reference') or '')
    if event.get('event') != 'charge.success' or not reference:
        return JsonResponse({'success': True})
    try:
        subscription = Subscription.objects.filter(reference=reference).first()
        if subscription is not None:
            activate_subscription(subscription)
        else:
            complete_paid_signup(reference)
    except ConflictError as exc:
        if exc.code == SIGNUP_IN_PROGRESS:
            # The browser is completing it right now; if that fails, Paystack's retry finishes it.
            return JsonResponse({'success': False}, status=503)
        # Paid, but the account can't be created (e.g. the email signed up meanwhile): needs a refund.
        logger.error('Paid signup could not be completed, refund needed. reference=%s: %s', reference, exc.message)
    except ValidationError as exc:
        # Nothing to do (expired, already done, or not paid); a 2xx stops Paystack retrying.
        logger.info('Paystack webhook ignored for %s: %s', reference, exc.message)
    # Other errors propagate as 500 so Paystack retries later.
    return JsonResponse({'success': True})
