from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

from botocore.exceptions import BotoCoreError, ClientError
from django.http import JsonResponse
from django.shortcuts import redirect
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from hr_app_backend.authentication.serializers import parse_json_body
from hr_app_backend.authentication.services import validate_employee_invite
from hr_app_backend.authentication.views.helpers import error_response, require_user
from hr_app_backend.file_management.services.s3 import (
    platform_bucket_name as _storage_bucket,
    platform_s3_client as _s3_client,
    safe_folder_key as _safe_folder,
)
from hr_app_backend.utils.errors import AppError, NotFoundError, ValidationError


# Profile pictures appear on pages shown before sign-in (e.g. the invite page);
# everything else (employee documents) needs a signed-in user.
PUBLIC_UPLOAD_FOLDERS = ('employee-avatars/', 'employees/avatars/')


def _is_public_key(key):
    return key.startswith(PUBLIC_UPLOAD_FOLDERS)


def _owner_prefix(user):
    """Documents live under their company (or, for standalone accounts, their user)."""
    organization_id = getattr(getattr(user, 'profile', None), 'organization_id', None)
    return f'orgs/{organization_id}' if organization_id else f'users/{user.pk}'


def health_check(_request):
    return JsonResponse({"status": "ok", "version": "v1"})



@csrf_exempt
@require_http_methods(['POST'])
def upload_presign_view(request):
    try:
        payload = parse_json_body(request)
        invite_token = str(payload.get('invite_token') or '').strip()
        user = None
        if invite_token:
            validate_employee_invite(invite_token)
        else:
            user = require_user(request)

        filename = str(payload.get('filename') or '').strip()
        content_type = str(payload.get('content_type') or payload.get('contentType') or '').strip()
        file_size = payload.get('file_size', payload.get('fileSize'))
        folder = _safe_folder(str(payload.get('folder') or ''))
        if invite_token and folder != 'employee-avatars':
            raise ValidationError('Employee invitations may only upload profile pictures.')

        if not filename:
            raise ValidationError('Filename is required.')
        if not content_type:
            raise ValidationError('Content type is required.')
        if _is_public_key(f'{folder}/') and not content_type.startswith('image/'):
            # Public folders are served without sign-in, so they may only hold pictures.
            raise ValidationError('Only images can be uploaded to this folder.')
        if content_type.startswith('image/'):
            allowed_image_types = {'image/jpeg', 'image/png', 'image/webp', 'image/gif'}
            if content_type not in allowed_image_types:
                raise ValidationError('Unsupported image type. Use PNG, JPG, WEBP, or GIF.')
            try:
                image_size = int(file_size)
            except (TypeError, ValueError) as exc:
                raise ValidationError('Image file size is required.') from exc
            if image_size <= 0:
                raise ValidationError('Image file size must be greater than zero.')
            if image_size > 5 * 1024 * 1024:
                raise ValidationError('Image must not exceed 5 MB.')
            size = image_size
        else:
            try:
                document_size = int(file_size)
            except (TypeError, ValueError) as exc:
                raise ValidationError('Document file size is required.') from exc
            if document_size <= 0:
                raise ValidationError('Document file size must be greater than zero.')
            if document_size > 10 * 1024 * 1024:
                raise ValidationError('Document must not exceed 10 MB.')
            size = document_size

        bucket = _storage_bucket()
        suffix = Path(filename).suffix.lower()
        object_name = f'{uuid4().hex}{suffix}'
        key = f'{folder}/{object_name}' if folder else object_name
        if user is not None and not _is_public_key(key):
            key = f'{_owner_prefix(user)}/{key}'
        client = _s3_client()
        # ContentLength is signed into the URL, so S3 refuses a body bigger than the size checked above.
        url = client.generate_presigned_url(
            'put_object',
            Params={'Bucket': bucket, 'Key': key, 'ContentType': content_type, 'ContentLength': size},
            ExpiresIn=900,
        )

        return JsonResponse({
            'method': 'PUT',
            'url': url,
            'headers': {'Content-Type': content_type},
            'key': key,
            'public_url': request.build_absolute_uri(f'/api/v1/uploads/files/{quote(key, safe="/")}/'),
        })
    except (BotoCoreError, ClientError):
        return error_response(AppError('Could not create the S3 upload URL.', status_code=502))
    except AppError as exc:
        return error_response(exc)


@require_http_methods(['GET'])
def upload_file_view(request, key):
    try:
        safe_key = _safe_folder(key)
        if not safe_key or safe_key != key.strip('/'):
            raise ValidationError('File key is invalid.')
        if not _is_public_key(safe_key):
            user = require_user(request)
            owner = safe_key.split('/', 2)
            # shortcut: keys from before owner prefixes are readable by any signed-in user; they keep their unguessable uuid.
            if owner[0] in ('orgs', 'users') and (len(owner) < 3 or f'{owner[0]}/{owner[1]}' != _owner_prefix(user)):
                raise NotFoundError('File not found.')
        url = _s3_client().generate_presigned_url(
            'get_object',
            Params={'Bucket': _storage_bucket(), 'Key': safe_key},
            ExpiresIn=300,
        )
        return redirect(url)
    except (BotoCoreError, ClientError):
        return error_response(AppError('Could not retrieve the S3 file.', status_code=502))
    except AppError as exc:
        return error_response(exc)
