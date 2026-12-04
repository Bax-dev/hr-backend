import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase

from hr_app_backend.authentication.models import Organization, UserProfile

from .models import PlatformRecord
from .views import communication_detail_view, module_collection_view

REQUIRE_USER = 'hr_app_backend.platform.views.require_user'


def _company_admin(username, organization):
    user = get_user_model().objects.create_user(username=username, email=f'{username}@example.com', password='x')
    UserProfile.objects.create(user=user, account_type=UserProfile.ACCOUNT_TYPE_COMPANY, organization=organization)
    return user


class HcmModuleTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.acme = Organization.objects.create(name='Acme', email='hr@acme.com', phone='1')
        self.other = Organization.objects.create(name='Other', email='hr@other.com', phone='2')
        self.admin = _company_admin('admin', self.acme)
        self.other_admin = _company_admin('other', self.other)
        self.staff = get_user_model().objects.create_user(username='staff', email='s@acme.com', password='x')
        UserProfile.objects.create(
            user=self.staff, account_type=UserProfile.ACCOUNT_TYPE_INDIVIDUAL, organization=self.acme,
        )

    def _call(self, user, method, view, body=None, **kwargs):
        data = json.dumps(body) if body is not None else ''
        request = getattr(self.factory, method)('/', data=data, content_type='application/json')
        with patch(REQUIRE_USER, return_value=user):
            return view(request, **kwargs)

    def _create(self, user, module, body):
        return self._call(user, 'post', module_collection_view, body, module=module)

    def test_crud_round_trip(self):
        created = self._create(self.admin, 'compensation', {'employeeName': 'Ada', 'status': 'Pending', 'id': 'spoofed'})
        self.assertEqual(created.status_code, 201)
        record = json.loads(created.content)['data']['record']
        self.assertNotEqual(record['id'], 'spoofed')

        updated = self._call(
            self.admin, 'patch', communication_detail_view, {'status': 'Approved'},
            record_pk=record['id'], module='compensation',
        )
        self.assertEqual(json.loads(updated.content)['data']['record'], {**record, 'status': 'Approved'})

        listed = json.loads(self._call(self.admin, 'get', module_collection_view, module='compensation').content)
        self.assertEqual([r['id'] for r in listed['data']['records']], [record['id']])

        deleted = self._call(self.admin, 'delete', communication_detail_view, record_pk=record['id'], module='compensation')
        self.assertEqual(deleted.status_code, 200)
        self.assertFalse(PlatformRecord.objects.exists())

    def test_every_hcm_module_is_routable(self):
        for slug, _label in PlatformRecord.HCM_MODULES:
            self.assertEqual(self._create(self.admin, slug, {'name': slug}).status_code, 201, slug)

    def test_search_finds_survey_responses_by_survey_id(self):
        self._create(self.admin, 'survey-responses', {'surveyId': 'abc-1', 'answers': []})
        self._create(self.admin, 'survey-responses', {'surveyId': 'xyz-2', 'answers': []})
        request = self.factory.get('/', {'search': 'abc-1'})
        with patch(REQUIRE_USER, return_value=self.admin):
            body = json.loads(module_collection_view(request, module='survey-responses').content)
        self.assertEqual([r['surveyId'] for r in body['data']['records']], ['abc-1'])

    def test_search_ignores_json_keys(self):
        self._create(self.admin, 'survey-responses', {'surveyId': 'abc-1'})
        request = self.factory.get('/', {'search': 'surveyId'})
        with patch(REQUIRE_USER, return_value=self.admin):
            body = json.loads(module_collection_view(request, module='survey-responses').content)
        self.assertEqual(body['data']['records'], [])

    def test_other_company_cannot_see_or_change_records(self):
        record = json.loads(self._create(self.admin, 'benefits', {'planName': 'Health'}).content)['data']['record']
        listed = json.loads(self._call(self.other_admin, 'get', module_collection_view, module='benefits').content)
        self.assertEqual(listed['data']['records'], [])
        response = self._call(
            self.other_admin, 'patch', communication_detail_view, {'planName': 'Hacked'},
            record_pk=record['id'], module='benefits',
        )
        self.assertEqual(response.status_code, 404)

    def test_staff_cannot_use_admin_modules(self):
        self.assertEqual(self._create(self.staff, 'compensation', {'employeeName': 'Me'}).status_code, 403)

    def test_non_object_body_is_rejected(self):
        response = self._create(self.admin, 'learning', ['not', 'an', 'object'])
        self.assertEqual(response.status_code, 400)
        self.assertFalse(PlatformRecord.objects.exists())

    def test_get_detail_does_not_touch_record(self):
        record = json.loads(self._create(self.admin, 'surveys', {'surveyName': 'Pulse'}).content)['data']['record']
        before = PlatformRecord.objects.get(pk=record['id']).updated_at
        self._call(self.admin, 'get', communication_detail_view, record_pk=record['id'], module='surveys')
        self.assertEqual(PlatformRecord.objects.get(pk=record['id']).updated_at, before)
