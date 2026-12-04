import hashlib
import hmac
import json
from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from hr_app_backend.authentication.models import Organization, UserProfile
from hr_app_backend.utils import today_local
from hr_app_backend.utils.errors import ValidationError

from .models import Subscription
from .services.billing import initialize_subscription_payment

PAYSTACK = 'hr_app_backend.billing.services.billing.get_paystack_client'
SECRET = 'sk_test_webhook_secret'


class CheckoutRulesTests(TestCase):
    def setUp(self):
        self.organization = Organization.objects.create(name='Acme', email='owner@example.com', phone='1')
        self.user = get_user_model().objects.create_user(username='owner', email='owner@example.com', password='x')
        UserProfile.objects.create(
            user=self.user, account_type=UserProfile.ACCOUNT_TYPE_COMPANY, organization=self.organization,
        )
        self.paystack = MagicMock()
        self.paystack.initialize_transaction.return_value = {'data': {'authorization_url': 'https://pay.test/x'}}
        for target, value in [
            (PAYSTACK, self.paystack),
            ('hr_app_backend.billing.services.billing.allowed_callback_origins', {'https://app.test'}),
        ]:
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _init(self, **payload):
        data = {'provider': 'paystack', 'callback_url': 'https://app.test/billing/callback', **payload}
        return initialize_subscription_payment(self.user, data)

    def test_client_cannot_choose_the_end_date(self):
        subscription = self._init(plan='free_trial', end_date='2099-12-31', start_date='2000-01-01')
        self.assertEqual(subscription.start_date, today_local())
        self.assertEqual(subscription.end_date, today_local() + timedelta(days=14))

    def test_free_trial_only_once_per_company(self):
        self._init(plan='free_trial')
        with self.assertRaises(ValidationError):
            self._init(plan='free_trial')

    def test_annual_checkout_does_not_reuse_a_pending_monthly_one(self):
        monthly = self._init(plan='starter', billing_cycle='monthly')
        annual = self._init(plan='starter', billing_cycle='annual')
        self.assertNotEqual(monthly.pk, annual.pk)
        self.assertEqual(annual.amount, Decimal('150000.00'))
        self.assertEqual(annual.currency, 'NGN')
        # Same price within a day reuses the open checkout instead of opening another.
        self.assertEqual(self._init(plan='starter', billing_cycle='annual').pk, annual.pk)

    @override_settings(PAYSTACK_SECRET_KEY=SECRET)
    def test_signed_webhook_activates_a_paid_subscription(self):
        subscription = self._init(plan='starter', billing_cycle='monthly')
        self.paystack.verify_transaction.return_value = {
            'status': True,
            'data': {'status': 'success', 'reference': subscription.reference, 'amount': 1500000, 'currency': 'NGN', 'id': 7},
        }
        body = json.dumps({'event': 'charge.success', 'data': {'reference': subscription.reference}}).encode()
        url = '/api/v1/billing/paystack/webhook/'

        forged = self.client.post(url, body, content_type='application/json', HTTP_X_PAYSTACK_SIGNATURE='bad')
        self.assertEqual(forged.status_code, 400)
        subscription.refresh_from_db()
        self.assertEqual(subscription.status, Subscription.STATUS_PENDING)

        signature = hmac.new(SECRET.encode(), body, hashlib.sha512).hexdigest()
        response = self.client.post(url, body, content_type='application/json', HTTP_X_PAYSTACK_SIGNATURE=signature)
        self.assertEqual(response.status_code, 200)
        subscription.refresh_from_db()
        self.assertEqual(subscription.status, Subscription.STATUS_ACTIVE)
