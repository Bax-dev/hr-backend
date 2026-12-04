import logging
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from urllib.parse import urlsplit

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from hr_app_backend.authentication.models import Organization
from hr_app_backend.billing.models import Subscription
from hr_app_backend.third_parties import PaystackError, get_paystack_client
from hr_app_backend.utils import ValidationError, generate_uuid4, get_env, get_list, timedelta, today_local

logger = logging.getLogger(__name__)

PLAN_PRICES = {
    Subscription.PLAN_STARTER: {
        'monthly': Decimal('15000.00'),
        'annual': Decimal('150000.00'),
    },
    Subscription.PLAN_GROWTH: {
        'monthly': Decimal('35000.00'),
        'annual': Decimal('350000.00'),
    },
}

TRIAL_DURATION_DAYS = 14
CURRENCY = 'NGN'  # PLAN_PRICES are in naira; the client never picks the currency.
PENDING_REUSE_WINDOW = timedelta(hours=24)


def _origin(url):
    parts = urlsplit(url or '')
    if parts.scheme not in {'http', 'https'} or not parts.netloc:
        return None
    return f'{parts.scheme}://{parts.netloc}'.lower()


def allowed_callback_origins():
    """Origins the payment provider may send the customer back to.

    ``PAYMENT_CALLBACK_ALLOWED_ORIGINS`` (comma-separated) wins; otherwise the
    origins of ``FRONTEND_BILLING_URL`` / ``FRONTEND_LOGIN_URL`` are used.
    """
    configured = get_list('PAYMENT_CALLBACK_ALLOWED_ORIGINS', default=[])
    if not configured:
        configured = [get_env('FRONTEND_BILLING_URL', ''), get_env('FRONTEND_LOGIN_URL', '')]
    return {origin for origin in (_origin(value) for value in configured) if origin}


def validate_callback_url(callback_url):
    """Reject callback URLs that would turn checkout into an open redirect.

    Without this, anyone could start a checkout whose post-payment redirect
    lands the customer on a look-alike phishing page.
    """
    origin = _origin(callback_url)
    if origin is None:
        raise ValidationError('Callback URL must be an absolute http(s) URL.')
    allowed = allowed_callback_origins()
    if not allowed:
        # Fail closed in production: an open redirect after payment is a phishing tool.
        if not settings.DEBUG:
            logger.error('PAYMENT_CALLBACK_ALLOWED_ORIGINS is not set; refusing callback %s.', origin)
            raise ValidationError('Payments are not configured on the server yet. Please contact support.')
        return callback_url
    if origin not in allowed:
        raise ValidationError('Callback URL is not an allowed destination.')
    return callback_url


def public_provider_response(response):
    """The subset of a gateway response that is safe to hand to the browser.

    Full responses include customer details, card BIN/last4, authorization
    codes and the payer's IP address; none of that belongs in an API response.
    """
    response = response or {}
    data = response.get('data') or {}
    return {
        'status': response.get('status'),
        'message': response.get('message'),
        'data': {
            'status': data.get('status'),
            'reference': data.get('reference') or data.get('tx_ref'),
            'amount': data.get('amount'),
            'currency': data.get('currency'),
            'paid_at': data.get('paid_at') or data.get('paidAt') or data.get('created_at'),
            'channel': data.get('channel') or data.get('payment_type'),
        },
    }


def _plan_days(plan, billing_cycle):
    """Length of the plan. Dates are always set by the server, never by the client."""
    if plan == Subscription.PLAN_FREE_TRIAL:
        return TRIAL_DURATION_DAYS
    if plan == Subscription.PLAN_ENTERPRISE:
        raise ValidationError('Enterprise plans require a demo booking, not online checkout.')
    return 365 if billing_cycle == 'annual' else 30


def _resolve_amount(plan, *, billing_cycle):
    if plan == Subscription.PLAN_FREE_TRIAL:
        return Decimal('0.00')
    if plan in PLAN_PRICES:
        if billing_cycle not in {'monthly', 'annual'}:
            raise ValidationError('Billing cycle must be monthly or annual.')
        return PLAN_PRICES[plan][billing_cycle]
    raise ValidationError('Unsupported plan for online checkout.')


def _minor_units(amount):
    return str((amount * Decimal('100')).quantize(Decimal('1'), rounding=ROUND_HALF_UP))


def _build_reference(provider):
    prefix = 'pst' if provider == Subscription.PROVIDER_PAYSTACK else 'flw'
    return f"{prefix}_{str(generate_uuid4()).replace('-', '')[:24]}"


def _subscription_metadata(subscription):
    return {
        'subscription_id': str(subscription.id),
        'organization_id': str(subscription.organization_id),
        'plan': subscription.plan,
        'start_date': subscription.start_date.isoformat(),
        'end_date': subscription.end_date.isoformat() if subscription.end_date else None,
    }


def _initialize_with_paystack(subscription, *, email, callback_url):
    response = get_paystack_client().initialize_transaction(
        email=email,
        amount=_minor_units(subscription.amount),
        reference=subscription.reference,
        callback_url=callback_url or None,
        metadata=_subscription_metadata(subscription),
        currency=subscription.currency,
    )
    data = response.get('data') or {}
    subscription.payment_url = data.get('authorization_url', '')
    subscription.access_code = data.get('access_code', '')
    subscription.provider_response = response
    subscription.save(update_fields=['payment_url', 'access_code', 'provider_response', 'updated_at'])
    return response


def _amount_matches(subscription, reported, *, minor_units):
    try:
        value = Decimal(str(reported))
    except (InvalidOperation, TypeError, ValueError):
        return False
    if minor_units:
        value = value / Decimal('100')
    return value == subscription.amount


def _check_paystack(subscription):
    """Ask Paystack about the payment. Network call; must run outside DB locks."""
    response = get_paystack_client().verify_transaction(subscription.reference)
    data = response.get('data') or {}
    paid = (
        bool(response.get('status'))
        and data.get('status') == 'success'
        and data.get('reference') in (None, subscription.reference)
        and _amount_matches(subscription, data.get('amount'), minor_units=True)
        and str(data.get('currency') or '').upper() == subscription.currency.upper()
    )
    return response, paid


def initialize_subscription_payment(user, payload):
    profile = getattr(user, 'profile', None)
    organization = getattr(profile, 'organization', None)
    plan = payload['plan']
    provider = payload['provider']
    billing_cycle = payload.get('billing_cycle') or 'monthly'
    if getattr(profile, 'account_type', None) == 'individual':
        raise ValidationError('Personal subscriptions are not available. Use company signup to choose a plan.')
    if organization is None:
        raise ValidationError('A subscription owner is required.')
    if provider != Subscription.PROVIDER_PAYSTACK:
        raise ValidationError('Only Paystack payments are supported.')
    days = _plan_days(plan, billing_cycle)
    amount = _resolve_amount(plan, billing_cycle=billing_cycle)
    start_date = today_local()
    fields = {
        'organization': organization, 'created_by': user, 'plan': plan, 'provider': provider,
        'amount': amount, 'currency': CURRENCY,
        'start_date': start_date, 'end_date': start_date + timedelta(days=days),
    }

    if plan == Subscription.PLAN_FREE_TRIAL:
        with transaction.atomic():
            # Lock the company row so two parallel requests can't both pass the check.
            Organization.objects.select_for_update().filter(pk=organization.pk).first()
            if Subscription.objects.filter(organization=organization, plan=plan).exists():
                raise ValidationError('Your company has already used its free trial.')
            return Subscription.objects.create(
                **fields,
                reference=_build_reference(provider),
                status=Subscription.STATUS_ACTIVE,
                paid_at=timezone.now(),
                provider_response={'status': True, 'message': 'Free trial activated.', 'data': {'billing_cycle': 'trial'}},
            )

    email = (payload.get('email') or user.email or organization.email or '').strip()
    callback_url = (payload.get('callback_url') or '').strip()
    if not email:
        raise ValidationError('A customer email is required to initialize payment.')
    if not callback_url:
        raise ValidationError('Callback URL is required for Paystack payments.')
    validate_callback_url(callback_url)

    # Reuse a recent unpaid checkout only when it is for the same price; an older
    # or different one (e.g. monthly vs annual) gets a fresh checkout.
    pending = Subscription.objects.filter(
        organization=organization, plan=plan, provider=provider, amount=amount,
        status=Subscription.STATUS_PENDING, created_at__gte=timezone.now() - PENDING_REUSE_WINDOW,
    ).exclude(payment_url='').order_by('-created_at').first()
    if pending is not None:
        return pending

    subscription = Subscription.objects.create(**fields, reference=_build_reference(provider))
    # The gateway call runs outside any transaction so a slow Paystack never holds a DB connection.
    try:
        _initialize_with_paystack(subscription, email=email, callback_url=callback_url)
    except PaystackError:
        subscription.status = Subscription.STATUS_FAILED
        subscription.save(update_fields=['status', 'updated_at'])
        raise
    return subscription


def verify_subscription_payment(user, payload):
    """Confirm a checkout with the gateway and activate the subscription.

    * Re-verifying an already active subscription is a no-op (no second gateway
      call, and a later odd gateway answer can never flip it to failed).
    * Payment only counts when the gateway reports the exact amount and
      currency we charged for this reference.
    * The gateway call runs outside any transaction; the status change is then
      applied under a row lock so concurrent verifies apply it once.
    """
    profile = getattr(user, 'profile', None)
    organization = getattr(profile, 'organization', None)
    owner_filter = {'created_by': user} if organization is None else {'organization': organization}
    try:
        subscription = Subscription.objects.get(reference=payload['reference'], **owner_filter)
    except Subscription.DoesNotExist as exc:
        raise ValidationError('Subscription payment reference was not found.') from exc

    provider = payload.get('provider') or subscription.provider
    if provider != subscription.provider:
        raise ValidationError('Provider does not match the subscription reference.')
    return activate_subscription(subscription)


def activate_subscription(subscription):
    """Ask Paystack about ``subscription`` and activate it if paid. Used by verify and the webhook."""
    if subscription.status == Subscription.STATUS_ACTIVE:
        return subscription, public_provider_response(subscription.provider_response), True

    response, paid = _check_paystack(subscription)

    with transaction.atomic():
        subscription = Subscription.objects.select_for_update().get(pk=subscription.pk)
        if subscription.status == Subscription.STATUS_ACTIVE:
            return subscription, public_provider_response(subscription.provider_response), True

        data = response.get('data') or {}
        subscription.provider_response = response
        subscription.gateway_transaction_id = str(data.get('id', '') or '')
        if paid:
            # The plan starts on the day it is paid, not the day checkout was opened.
            if subscription.end_date:
                length = subscription.end_date - subscription.start_date
                subscription.start_date = today_local()
                subscription.end_date = subscription.start_date + length
            subscription.status = Subscription.STATUS_ACTIVE
            subscription.paid_at = timezone.now()
        else:
            # A payment that is still processing/abandoned stays pending so the
            # customer can finish it; only an explicit gateway failure fails it.
            gateway_status = str(data.get('status') or '').lower()
            if gateway_status in {'failed', 'reversed', 'cancelled'}:
                subscription.status = Subscription.STATUS_FAILED
            elif gateway_status in {'success', 'successful'}:
                logger.error(
                    'Gateway reported success with mismatched amount/currency. subscription=%s reference=%s',
                    subscription.pk, subscription.reference,
                )
                subscription.status = Subscription.STATUS_FAILED
        subscription.save(update_fields=[
            'provider_response', 'gateway_transaction_id', 'status', 'paid_at', 'start_date', 'end_date', 'updated_at',
        ])

    return subscription, public_provider_response(response), paid
