"""Encrypted token persistence and refresh helpers for the PMS BFF."""

from datetime import datetime, timezone as datetime_timezone
import hashlib
import logging

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.utils import timezone
import requests

from .models import OAuthTokenSession

logger = logging.getLogger(__name__)
SAFE_AUTH_ERROR_CODES = {
    'access_denied',
    'invalid_client',
    'invalid_grant',
    'invalid_request',
    'invalid_scope',
    'invalid_response',
    'incomplete_token_response',
    'network_error',
    'unauthorized_client',
    'unknown_error',
    'unsupported_grant_type',
}


def safe_error_code(value):
    return value if isinstance(value, str) and value in SAFE_AUTH_ERROR_CODES else 'provider_error'


def _fernet():
    key = settings.TOKEN_ENCRYPTION_KEY
    if not key:
        raise ImproperlyConfigured(
            'TOKEN_ENCRYPTION_KEY is required when PMS_BFF_SESSIONS is enabled.'
        )
    try:
        return Fernet(key.encode())
    except (TypeError, ValueError) as exc:
        raise ImproperlyConfigured('TOKEN_ENCRYPTION_KEY must be a Fernet key.') from exc


def encrypt(value):
    return _fernet().encrypt(str(value).encode()).decode()


def decrypt(value):
    try:
        return _fernet().decrypt(value.encode()).decode()
    except (InvalidToken, ValueError) as exc:
        raise ImproperlyConfigured('Stored OAuth token could not be decrypted.') from exc


def session_hash(session_key):
    return hashlib.sha256(session_key.encode()).hexdigest()


def store_tokens(session_key, user, token, *, record=None):
    expires_at = token.get('expires_at')
    if expires_at is None:
        expires_in = int(token.get('expires_in', 7200))
        expires_at = timezone.now().timestamp() + expires_in
    expiry = datetime.fromtimestamp(float(expires_at), tz=datetime_timezone.utc)
    values = {
        'user': user,
        'access_token_encrypted': encrypt(token['access_token']),
        'refresh_token_encrypted': encrypt(token['refresh_token']),
        'id_token_encrypted': encrypt(token.get('id_token') or decrypt(record.id_token_encrypted)),
        'access_expires_at': expiry,
    }
    if record:
        for key, value in values.items():
            setattr(record, key, value)
        record.save(update_fields=list(values))
        return record
    return OAuthTokenSession.objects.create(
        session_key_hash=session_hash(session_key),
        **values,
    )


def token_dict(record):
    return {
        'access_token': decrypt(record.access_token_encrypted),
        'refresh_token': decrypt(record.refresh_token_encrypted),
        'id_token': decrypt(record.id_token_encrypted),
    }


def refresh_if_needed(record, *, margin_seconds=300):
    now = timezone.now()
    if (record.access_expires_at - now).total_seconds() > margin_seconds:
        return True
    old = token_dict(record)
    try:
        response = requests.post(
            f"{settings.OIDC_ISSUER.rstrip('/')}/token/",
            data={
                'grant_type': 'refresh_token',
                'refresh_token': old['refresh_token'],
                'scope': 'openid profile email procurement',
            },
            auth=(settings.OIDC_CLIENT_ID, settings.OIDC_CLIENT_SECRET),
            timeout=10,
        )
    except requests.RequestException:
        return False, 'network_error', 'Token endpoint could not be reached.'
    if not response.ok:
        try:
            error_body = response.json()
            error_code = safe_error_code(error_body.get('error', 'unknown_error'))
            error_description = error_body.get('error_description', '')
        except ValueError:
            error_code = 'invalid_response'
            error_description = ''
        return False, error_code, error_description
    try:
        refreshed = response.json()
    except ValueError:
        return False, 'invalid_response', 'Token endpoint returned invalid JSON.'
    if not refreshed.get('access_token') or not refreshed.get('refresh_token'):
        return False, 'incomplete_token_response', ''
    refreshed.setdefault('id_token', old['id_token'])
    refreshed['expires_at'] = now.timestamp() + int(refreshed.get('expires_in', 7200))
    store_tokens(record.session_key_hash, record.user, refreshed, record=record)
    return True


def revoke(record):
    tokens = token_dict(record)
    for token, hint in (
        (tokens['refresh_token'], 'refresh_token'),
        (tokens['access_token'], 'access_token'),
    ):
        try:
            response = requests.post(
                f"{settings.OIDC_ISSUER.rstrip('/')}/revoke_token/",
                data={'token': token, 'token_type_hint': hint},
                auth=(settings.OIDC_CLIENT_ID, settings.OIDC_CLIENT_SECRET),
                timeout=10,
            )
            if not response.ok:
                logger.warning(
                    'OAuth token revocation returned HTTP %s',
                    response.status_code,
                )
        except requests.RequestException:
            logger.warning('OAuth token revocation request failed')
    return tokens
