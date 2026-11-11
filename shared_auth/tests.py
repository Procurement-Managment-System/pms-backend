from datetime import timedelta
import time
from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock, patch

from authlib.integrations.base_client.errors import OAuthError
from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from .models import AuthIdentity, OAuthTokenSession
from .oauth import oauth
from .token_store import decrypt, encrypt, session_hash


TEST_FERNET_KEY = Fernet.generate_key().decode()
AUTH_ISSUER = 'https://auth.example.test/o'
CLIENT_ID = 'test-pms-client'
CLIENT_SECRET = 'test-pms-secret'
CALLBACK_URI = 'http://localhost:8000/auth/callback/'
POST_LOGOUT_URI = 'https://pms.example.test/'
ACCESS_TOKEN = 'test-access-token-do-not-log'
REFRESH_TOKEN = 'test-refresh-token-do-not-log'
ID_TOKEN = 'test-id-token-do-not-log'


@override_settings(
    PMS_BFF_SESSIONS=True,
    TOKEN_ENCRYPTION_KEY=TEST_FERNET_KEY,
    OIDC_ISSUER=AUTH_ISSUER,
    OIDC_CLIENT_ID=CLIENT_ID,
    OIDC_CLIENT_SECRET=CLIENT_SECRET,
    OIDC_REDIRECT_URI=CALLBACK_URI,
    PMS_POST_LOGOUT_REDIRECT_URI=POST_LOGOUT_URI,
    FRONTEND_URL='http://localhost:5173',
    PMS_SESSION_IDLE_TIMEOUT=7200,
    PMS_SESSION_MAX_AGE=28800,
)
class SharedAuthBFFTests(TestCase):
    def setUp(self):
        self.user_model = get_user_model()

    def token_response(self, *, userinfo=None):
        return {
            'access_token': ACCESS_TOKEN,
            'refresh_token': REFRESH_TOKEN,
            'id_token': ID_TOKEN,
            'expires_in': 7200,
            'userinfo': userinfo or {
                'sub': 'auth-subject-1',
                'iss': AUTH_ISSUER,
            },
        }

    def userinfo_response(self, **overrides):
        values = {
            'sub': 'auth-subject-1',
            'email': 'purchaser@example.test',
            'name': 'Pat Purchaser',
            'given_name': 'Pat',
            'family_name': 'Purchaser',
            'authorized_systems': ['procurement'],
        }
        values.update(overrides)
        return values

    def create_bff_session(self, *, expires_in=7200):
        user = self.user_model.objects.create_user(
            username='pms-user',
            email='purchaser@example.test',
        )
        self.client.force_login(user)
        key = self.client.session.session_key
        record = OAuthTokenSession.objects.create(
            session_key_hash=session_hash(key),
            user=user,
            access_token_encrypted=encrypt(ACCESS_TOKEN),
            refresh_token_encrypted=encrypt(REFRESH_TOKEN),
            id_token_encrypted=encrypt(ID_TOKEN),
            access_expires_at=timezone.now() + timedelta(seconds=expires_in),
        )
        return user, record

    def install_oidc_state(self, *, state, nonce='expected-nonce'):
        session = self.client.session
        session[f'_state_greenhill_{state}'] = {
            'data': {
                'nonce': nonce,
                'code_verifier': 'test-code-verifier',
                'redirect_uri': CALLBACK_URI,
            },
            'exp': time.time() + 300,
        }
        session.save()

    @patch('shared_auth.views.oauth.greenhill.userinfo')
    @patch('shared_auth.views.oauth.greenhill.authorize_access_token')
    def test_callback_creates_session_and_encrypts_all_tokens(self, authorize, userinfo):
        authorize.return_value = self.token_response()
        userinfo.return_value = self.userinfo_response()

        response = self.client.get('/auth/callback/?code=one-time-code&state=valid-state')

        self.assertRedirects(response, 'http://localhost:5173', fetch_redirect_response=False)
        user = self.user_model.objects.get(email='purchaser@example.test')
        self.assertTrue(user.is_authenticated)
        identity = AuthIdentity.objects.get(user=user)
        self.assertEqual(identity.subject, 'auth-subject-1')
        record = OAuthTokenSession.objects.get(user=user)
        self.assertEqual(
            record.session_key_hash,
            session_hash(self.client.session.session_key),
        )
        self.assertEqual(decrypt(record.access_token_encrypted), ACCESS_TOKEN)
        self.assertEqual(decrypt(record.refresh_token_encrypted), REFRESH_TOKEN)
        self.assertEqual(decrypt(record.id_token_encrypted), ID_TOKEN)
        self.assertNotIn(REFRESH_TOKEN, record.refresh_token_encrypted)
        authorize.assert_called_once()
        userinfo.assert_called_once()

    @patch('shared_auth.views.oauth.greenhill.authorize_access_token')
    def test_auth_access_denied_redirects_to_no_access_without_logging_tokens(self, authorize):
        authorize.side_effect = OAuthError(
            error='access_denied',
            description=f'provider diagnostic containing {ACCESS_TOKEN}',
        )

        with self.assertLogs('shared_auth.views', level='WARNING') as captured:
            response = self.client.get('/auth/callback/?error=access_denied&state=state')

        self.assertRedirects(
            response,
            'http://localhost:5173/no-access',
            fetch_redirect_response=False,
        )
        log_output = '\n'.join(captured.output)
        self.assertNotIn(ACCESS_TOKEN, log_output)
        self.assertNotIn(REFRESH_TOKEN, log_output)
        self.assertNotIn(ID_TOKEN, log_output)
        self.assertFalse(OAuthTokenSession.objects.exists())

    @patch('shared_auth.views.oauth.greenhill.userinfo')
    @patch('shared_auth.views.oauth.greenhill.authorize_access_token')
    def test_userinfo_without_procurement_is_denied(self, authorize, userinfo):
        authorize.return_value = self.token_response()
        userinfo.return_value = self.userinfo_response(
            authorized_systems=['ismp'],
        )

        response = self.client.get('/auth/callback/?code=one-time-code&state=valid-state')

        self.assertRedirects(
            response,
            'http://localhost:5173/no-access',
            fetch_redirect_response=False,
        )
        self.assertFalse(self.user_model.objects.filter(email='purchaser@example.test').exists())
        self.assertFalse(AuthIdentity.objects.exists())
        self.assertFalse(OAuthTokenSession.objects.exists())
        userinfo.assert_called_once()

    @patch('shared_auth.views.oauth.greenhill.fetch_access_token')
    def test_authlib_state_mismatch_is_refused(self, fetch_access_token):
        response = self.client.get('/auth/callback/?code=one-time-code&state=unexpected-state')

        self.assertEqual(response.status_code, 400)
        self.assertFalse(self.user_model.objects.exists())
        fetch_access_token.assert_not_called()

    @patch('shared_auth.views.oauth.greenhill.parse_id_token', side_effect=ValueError('nonce mismatch'))
    @patch('shared_auth.views.oauth.greenhill.fetch_access_token')
    def test_authlib_nonce_mismatch_is_refused(self, fetch_access_token, parse_id_token):
        state = 'nonce-state'
        self.install_oidc_state(state=state)
        fetch_access_token.return_value = {
            'access_token': ACCESS_TOKEN,
            'refresh_token': REFRESH_TOKEN,
            'id_token': ID_TOKEN,
        }

        response = self.client.get(f'/auth/callback/?code=one-time-code&state={state}')

        self.assertEqual(response.status_code, 400)
        self.assertFalse(self.user_model.objects.exists())
        fetch_access_token.assert_called_once()
        parse_id_token.assert_called_once()

    @patch('shared_auth.views.oauth.greenhill.userinfo')
    @patch('shared_auth.views.oauth.greenhill.authorize_access_token')
    def test_session_returns_identity_without_oauth_tokens(self, authorize, userinfo):
        authorize.return_value = self.token_response()
        userinfo.return_value = self.userinfo_response()
        self.client.get('/auth/callback/?code=one-time-code&state=valid-state')

        response = self.client.get('/auth/session/')

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload['authenticated'])
        self.assertEqual(payload['user']['email'], 'purchaser@example.test')
        self.assertEqual(payload['user']['name'], 'Pat Purchaser')
        self.assertEqual(payload['user']['roles'], [])
        self.assertNotIn('access_token', payload)
        self.assertNotIn('refresh_token', payload)
        self.assertNotIn('id_token', payload)
        self.assertNotIn(ACCESS_TOKEN, response.content.decode())
        self.assertNotIn(REFRESH_TOKEN, response.content.decode())
        self.assertNotIn(ID_TOKEN, response.content.decode())

    @patch('shared_auth.token_store.requests.post')
    def test_renewal_rotates_refresh_token_within_five_minutes(self, post):
        _, record = self.create_bff_session(expires_in=240)
        response_body = {
            'access_token': 'rotated-access-token',
            'refresh_token': 'rotated-refresh-token',
            'expires_in': 7200,
        }
        post.return_value = Mock(ok=True, json=Mock(return_value=response_body))

        response = self.client.get('/auth/session/')

        record.refresh_from_db()
        self.assertTrue(response.json()['authenticated'])
        self.assertEqual(decrypt(record.refresh_token_encrypted), 'rotated-refresh-token')
        self.assertEqual(decrypt(record.access_token_encrypted), 'rotated-access-token')
        self.assertEqual(post.call_count, 1)
        self.assertEqual(post.call_args.kwargs['data']['grant_type'], 'refresh_token')
        self.assertEqual(post.call_args.kwargs['data']['refresh_token'], REFRESH_TOKEN)

    @patch('shared_auth.token_store.requests.post')
    def test_failed_renewal_ends_session_and_does_not_log_tokens(self, post):
        _, record = self.create_bff_session(expires_in=240)
        response_body = {
            'error': 'invalid_grant',
            'error_description': f'rejected token {REFRESH_TOKEN}',
        }
        post.return_value = Mock(
            ok=False,
            json=Mock(return_value=response_body),
        )

        with self.assertLogs('shared_auth.middleware', level='WARNING') as captured:
            response = self.client.get('/auth/session/')

        self.assertFalse(response.json()['authenticated'])
        self.assertFalse(OAuthTokenSession.objects.filter(pk=record.pk).exists())
        log_output = '\n'.join(captured.output)
        self.assertNotIn(ACCESS_TOKEN, log_output)
        self.assertNotIn(REFRESH_TOKEN, log_output)
        self.assertNotIn(ID_TOKEN, log_output)

    @patch('shared_auth.token_store.requests.post')
    def test_logout_revokes_tokens_and_returns_rp_logout_url(self, post):
        user, record = self.create_bff_session()
        post.return_value = Mock(ok=True, status_code=200)
        self.client = Client(enforce_csrf_checks=True)
        self.client.force_login(user)
        session_key = self.client.session.session_key
        record.session_key_hash = session_hash(session_key)
        record.save(update_fields=['session_key_hash'])
        csrf_response = self.client.get('/auth/session/')
        csrf_token = csrf_response.json()['csrfToken']

        response = self.client.post(
            '/auth/logout/',
            HTTP_X_CSRFTOKEN=csrf_token,
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload['authenticated'])
        logout_url = urlsplit(payload['logoutUrl'])
        self.assertEqual(logout_url.scheme, 'https')
        self.assertEqual(logout_url.netloc, 'auth.example.test')
        self.assertEqual(logout_url.path, '/o/logout/')
        query = parse_qs(logout_url.query)
        self.assertEqual(query['id_token_hint'], [ID_TOKEN])
        self.assertEqual(query['client_id'], [CLIENT_ID])
        self.assertEqual(query['post_logout_redirect_uri'], [POST_LOGOUT_URI])
        self.assertTrue(query.get('state', [''])[0])
        self.assertEqual(post.call_count, 2)
        self.assertFalse(OAuthTokenSession.objects.filter(pk=record.pk).exists())
        self.assertFalse(self.client.session.get('_auth_user_id'))
