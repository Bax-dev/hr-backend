from unittest.mock import MagicMock, patch

from django.test import RequestFactory

from hr_app_backend.authentication.models import Organization
from hr_app_backend.utils.throttles import client_identifier

from .base import AuthTestCase


class SuspensionTests(AuthTestCase):
    def test_suspending_a_company_ends_existing_sessions(self):
        token = self.login_token()
        self.assertEqual(self.get('me/', token).status_code, 200)
        Organization.objects.filter(pk=self.organization.pk).update(status=Organization.STATUS_SUSPENDED)
        self.assertEqual(self.get('me/', token).status_code, 401)


class UploadAccessTests(AuthTestCase):
    def _fetch(self, key, token=None):
        s3 = MagicMock()
        s3.generate_presigned_url.return_value = 'https://bucket.test/signed'
        headers = {'HTTP_AUTHORIZATION': f'Bearer {token}'} if token else {}
        with patch('hr_app_backend.api.v1.views._s3_client', return_value=s3), \
                patch('hr_app_backend.api.v1.views._storage_bucket', return_value='bucket'):
            return self.client.get(f'/api/v1/uploads/files/{key}/', **headers)

    def test_documents_need_a_signed_in_user(self):
        self.assertEqual(self._fetch('employees/documents/contract.pdf').status_code, 401)
        self.assertEqual(self._fetch('employees/documents/contract.pdf', self.login_token()).status_code, 302)

    def test_avatars_stay_public(self):
        self.assertEqual(self._fetch('employee-avatars/face.png').status_code, 302)


class ThrottleIdentityTests(AuthTestCase):
    def test_signed_in_callers_are_limited_per_user_not_per_ip(self):
        request = RequestFactory().get('/', HTTP_AUTHORIZATION=f'Bearer {self.login_token()}')
        self.assertEqual(client_identifier(request), f'user:{self.user.pk}')
        self.assertTrue(client_identifier(RequestFactory().get('/')).startswith('ip:'))


class PublicFolderUploadTests(AuthTestCase):
    def test_public_avatar_folder_only_takes_images(self):
        s3 = MagicMock()
        s3.generate_presigned_url.return_value = 'https://bucket.test/put'
        with patch('hr_app_backend.api.v1.views._s3_client', return_value=s3), \
                patch('hr_app_backend.api.v1.views._storage_bucket', return_value='bucket'):
            def presign(content_type):
                return self.client.post(
                    '/api/v1/uploads/presign/',
                    {'filename': 'x', 'content_type': content_type, 'file_size': 100, 'folder': 'employee-avatars'},
                    content_type='application/json', HTTP_AUTHORIZATION=f'Bearer {token}',
                )
            token = self.login_token()
            self.assertEqual(presign('text/html').status_code, 400)
            self.assertEqual(presign('image/png').status_code, 200)


class UploadOwnerTests(AuthTestCase):
    def test_documents_are_scoped_to_the_uploaders_company(self):
        s3 = MagicMock()
        s3.generate_presigned_url.return_value = 'https://bucket.test/x'
        token = self.login_token()
        with patch('hr_app_backend.api.v1.views._s3_client', return_value=s3), \
                patch('hr_app_backend.api.v1.views._storage_bucket', return_value='bucket'):
            presigned = self.client.post(
                '/api/v1/uploads/presign/',
                {'filename': 'c.pdf', 'content_type': 'application/pdf', 'file_size': 2048, 'folder': 'employees/documents'},
                content_type='application/json', HTTP_AUTHORIZATION=f'Bearer {token}',
            )
            key = presigned.json()['key']
            self.assertTrue(key.startswith(f'orgs/{self.organization.pk}/employees/documents/'))
            # The declared size is part of the signature, so S3 rejects a bigger body.
            self.assertEqual(s3.generate_presigned_url.call_args.kwargs['Params']['ContentLength'], 2048)

            mine = self.client.get(f'/api/v1/uploads/files/{key}/', HTTP_AUTHORIZATION=f'Bearer {token}')
            self.assertEqual(mine.status_code, 302)

            other_org = Organization.objects.create(name='Other', email='hr@other.test', phone='9')
            self.organization = other_org
            outsider = self.make_user('eve@other.test')
            outsider_token = self.login_token(outsider.email)
            theirs = self.client.get(f'/api/v1/uploads/files/{key}/', HTTP_AUTHORIZATION=f'Bearer {outsider_token}')
            self.assertEqual(theirs.status_code, 404)
