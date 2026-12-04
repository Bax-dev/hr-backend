from hr_app_backend.utils.errors import ValidationError


ALLOWED_PROVIDERS = {'paystack'}
ALLOWED_PLANS = {'free_trial', 'starter', 'growth', 'enterprise'}


def _value(payload, *keys, default=''):
    for key in keys:
        if key in payload and payload[key] is not None:
            return payload[key]
    return default


def initialize_subscription_payload(payload):
    provider = str(_value(payload, 'provider')).strip().lower()
    plan = str(_value(payload, 'plan')).strip().lower()

    if provider not in ALLOWED_PROVIDERS:
        raise ValidationError('Provider must be paystack.')
    if plan not in ALLOWED_PLANS:
        raise ValidationError('Unsupported subscription plan.')

    return {
        'provider': provider,
        'plan': plan,
        'email': _value(payload, 'email'),
        'callback_url': _value(payload, 'callback_url', 'callbackUrl', 'redirect_url', 'redirectUrl'),
        'billing_cycle': str(_value(payload, 'billing_cycle', 'billingCycle', default='monthly')).strip().lower() or 'monthly',
    }


def verify_subscription_payload(payload):
    reference = str(_value(payload, 'reference')).strip()
    provider = str(_value(payload, 'provider')).strip().lower()

    if not reference:
        raise ValidationError('Reference is required.')
    if provider and provider not in ALLOWED_PROVIDERS:
        raise ValidationError('Provider must be paystack.')

    return {
        'reference': reference,
        'provider': provider,
    }
