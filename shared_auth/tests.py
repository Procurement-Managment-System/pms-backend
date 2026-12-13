import base64
import hashlib
import json
from time import time
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from authlib.integrations.django_client import OAuth
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.sessions.models import Session
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client, TestCase, override_settings
from joserfc import jwt
from joserfc.jwk import RSAKey
from requests import Response

from suppliers.models import Supplier, SupplierAccount

from .models import AuthIdentity
from .oauth import register_greenhill
from .sessions import SSO_SESSION_KEY

ISSUER = "https://auth.example.test/o"
DISCOVERY = ISSUER + "/.well-known/openid-configuration/"
REDIRECT_URI = "https://pms.example.test/api/auth/callback/"
FRONTEND = "https://pms.example.test/"
LOGOUT = "https://auth.example.test/auth/logout-redirect/"
CLIENT_ID = "pms-test"
SUBJECT = "123"
TOKEN = "test-access-token"


@override_settings(
    PMS_SSO_ENABLED=True,
    OIDC_ISSUER=ISSUER,
    OIDC_DISCOVERY_URL=DISCOVERY,
    OIDC_CLIENT_ID=CLIENT_ID,
    OIDC_CLIENT_SECRET="test-secret",
    OIDC_REDIRECT_URI=REDIRECT_URI,
    OIDC_LOGOUT_URL=LOGOUT,
    FRONTEND_URL=FRONTEND,
    OIDC_POST_LOGOUT_REDIRECT_URI=FRONTEND + "signed-out",
)
class StaffSingleSignOnTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.key = RSAKey.generate_key(2048, parameters={"kid": "test-key"})
        cls.staff = get_user_model().objects.create_user(
            username="staff", email="staff@example.test", password="test-staff-password",
        )
        cls.staff.groups.add(Group.objects.get_or_create(name="Procurement Officer")[0])
        AuthIdentity.objects.create(issuer=ISSUER, subject=SUBJECT, user=cls.staff)
        cls.supplier_user = get_user_model().objects.create_user(
            username="supplier", password="test-supplier-password",
        )
        cls.supplier_user.groups.add(Group.objects.get(name="Supplier"))
        supplier = Supplier.objects.create(name="Test supplier", email="vendor@example.test")
        SupplierAccount.objects.create(user=cls.supplier_user, supplier=supplier)

    def setUp(self):
        self.client = Client(enforce_csrf_checks=True)
        registry = OAuth()
        register_greenhill(registry)
        self.start_patch(patch("shared_auth.views.oauth", registry))
        self.start_patch(patch("shared_auth.sessions.oauth", registry))
        self.start_patch(patch("requests.sessions.Session.send", side_effect=self.provider))
        self.token_claims = {"authorized_systems": ["PMS"], "sub": SUBJECT}
        self.userinfo_status = 200
        self.userinfo = {"authorized_systems": ["PMS"], "sub": SUBJECT}
        self.token_requests = 0
        self.include_id_token = True

    def start_patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def provider(self, request, **kwargs):
        response = Response()
        response.status_code = 200
        response.url = request.url
        if request.url == DISCOVERY:
            body = {
                "issuer": ISSUER,
                "authorization_endpoint": ISSUER + "/authorize/",
                "token_endpoint": ISSUER + "/token/",
                "jwks_uri": ISSUER + "/jwks/",
                "userinfo_endpoint": ISSUER + "/userinfo/",
                "id_token_signing_alg_values_supported": ["RS256"],
            }
        elif request.url == ISSUER + "/token/":
            self.token_requests += 1
            fields = parse_qs(request.body)
            self.assertEqual(fields["code"], ["test-code"])
            self.assertEqual(fields["redirect_uri"], [REDIRECT_URI])
            self.assertTrue(request.headers["Authorization"].startswith("Basic "))
            digest = hashlib.sha256(fields["code_verifier"][0].encode()).digest()
            self.assertEqual(
                base64.urlsafe_b64encode(digest).decode().rstrip("="),
                self.authorization["code_challenge"][0],
            )
            signed_token = jwt.encode(
                {"alg": "RS256", "kid": "test-key"},
                {
                    "iss": ISSUER,
                    "aud": CLIENT_ID,
                    "iat": int(time()),
                    "exp": int(time()) + 60,
                    "nonce": self.authorization["nonce"][0],
                    **self.token_claims,
                },
                self.key,
            )
            body = {"access_token": TOKEN, "token_type": "Bearer"}
            if self.include_id_token:
                body["id_token"] = signed_token
            else:
                body["userinfo"] = {"iss": ISSUER, **self.token_claims}
        elif request.url == ISSUER + "/jwks/":
            body = {"keys": [self.key.as_dict(private=False)]}
        elif request.url == ISSUER + "/userinfo/":
            self.assertEqual(request.headers["Authorization"], f"Bearer {TOKEN}")
            response.status_code = self.userinfo_status
            body = self.userinfo
        else:
            self.fail(f"Unexpected provider request {request.url}")
        response._content = json.dumps(body).encode()
        return response

    def begin(self):
        response = self.client.get("/api/auth/sso/login/")
        url = urlsplit(response["Location"])
        self.assertEqual(url.path, "/o/authorize/")
        self.authorization = parse_qs(url.query)
        self.assertEqual(self.authorization["scope"], ["openid profile email pms"])
        self.assertEqual(self.authorization["code_challenge_method"], ["S256"])

    def callback(self, state=None):
        return self.client.get("/api/auth/callback/", {
            "code": "test-code",
            "state": state if state is not None else self.authorization["state"][0],
        })

    def sign_in(self):
        self.begin()
        self.assertRedirects(self.callback(), FRONTEND, fetch_redirect_response=False)

    def session(self):
        return self.client.get("/api/auth/session/")

    def expire_recheck(self):
        session = self.client.session
        session[SSO_SESSION_KEY] = {**session[SSO_SESSION_KEY], "checked_at": 0}
        session.save()

    def password_login(self, username, password):
        csrf = self.session().json()["csrfToken"]
        return self.client.post(
            "/api/auth/login/",
            {"identifier": username, "password": password},
            content_type="application/json",
            HTTP_X_CSRFTOKEN=csrf,
        )

    def test_signed_callback_preserves_user_and_roles_and_logout_clears_session(self):
        self.sign_in()
        session = self.session()
        data = session.json()
        self.assertEqual(data["user"]["id"], str(self.staff.pk))
        self.assertEqual(data["user"]["roles"], ["Procurement Officer"])
        self.assertTrue(data["ssoEnabled"])
        self.assertEqual(data["authMethod"], "greenhill")
        self.assertNotIn(TOKEN, session.content.decode())
        self.assertIn("no-store", session["Cache-Control"])

        session_key = self.client.session.session_key
        result = self.client.post("/api/auth/logout/", HTTP_X_CSRFTOKEN=data["csrfToken"])
        redirect = urlsplit(result.json()["redirectTo"])
        self.assertEqual(redirect.path, "/auth/logout-redirect/")
        self.assertEqual(parse_qs(redirect.query)["next"], [FRONTEND + "signed-out"])
        self.assertFalse(Session.objects.filter(session_key=session_key).exists())
        self.assertFalse(self.session().json()["authenticated"])

    def test_wrong_state_does_not_exchange_the_code(self):
        self.begin()
        response = self.callback("wrong-state")
        self.assertIn("ssoError=verification_failed", response["Location"])
        self.assertEqual(self.token_requests, 0)
        self.assertFalse(self.session().json()["authenticated"])

    def test_token_with_wrong_nonce_issuer_or_audience_is_rejected(self):
        for override in (
            {"nonce": "other-login"},
            {"iss": "https://wrong.example.test/o"},
            {"aud": "other-system"},
        ):
            with self.subTest(override=override):
                self.token_claims = {"sub": SUBJECT, "authorized_systems": ["PMS"], **override}
                self.begin()
                self.assertIn("ssoError=verification_failed", self.callback()["Location"])
                self.assertFalse(self.session().json()["authenticated"])

    def test_token_response_without_signed_identity_is_rejected(self):
        self.include_id_token = False
        self.begin()
        self.assertIn("ssoError=verification_failed", self.callback()["Location"])
        self.assertFalse(self.session().json()["authenticated"])

    def test_first_login_creates_a_passwordless_user_with_only_pms_roles(self):
        group, _ = Group.objects.get_or_create(name="General User")
        self.token_claims.update(
            sub="new-staff", email="new-staff@example.test",
            roles=["pms.general_user", "eid.system_administrator", "pms.unknown"],
        )
        self.sign_in()

        identity = AuthIdentity.objects.get(issuer=ISSUER, subject="new-staff")
        user = identity.user
        self.assertTrue(identity.manages_roles)
        self.assertFalse(user.has_usable_password())
        self.assertFalse(user.is_staff)
        self.assertFalse(user.is_superuser)
        self.assertEqual(list(user.groups.all()), [group])
        self.assertEqual(self.session().json()["user"]["id"], str(user.pk))

        self.sign_in()
        self.assertEqual(self.session().json()["user"]["id"], str(user.pk))
        self.assertEqual(get_user_model().objects.filter(email=user.email).count(), 1)

    def test_first_login_maps_cfo_to_the_pms_group(self):
        group, _ = Group.objects.get_or_create(name="Chief Financial Officer")
        self.token_claims.update(
            sub="new-cfo", email="new-cfo@example.test",
            roles=["pms.chief_financial_officer"],
        )
        self.sign_in()

        identity = AuthIdentity.objects.get(issuer=ISSUER, subject="new-cfo")
        self.assertEqual(list(identity.user.groups.all()), [group])

    def test_first_login_does_not_attach_to_an_existing_email(self):
        self.token_claims.update(
            sub="different-subject", email=self.staff.email.upper(), roles=["pms.general_user"],
        )
        Group.objects.get_or_create(name="General User")
        self.begin()

        self.assertIn("ssoError=account_not_linked", self.callback()["Location"])
        self.assertFalse(AuthIdentity.objects.filter(subject="different-subject").exists())
        self.assertFalse(self.session().json()["authenticated"])

    def test_role_changes_reach_an_open_session_and_removal_ends_it(self):
        Group.objects.get_or_create(name="System Administrator")
        Group.objects.get_or_create(name="General User")
        self.token_claims.update(
            sub="managed-admin", email="managed-admin@example.test",
            roles=["pms.system_administrator"],
        )
        self.sign_in()
        user = AuthIdentity.objects.get(subject="managed-admin").user
        self.assertTrue(user.is_staff)
        self.assertFalse(user.is_superuser)

        self.userinfo = {
            "sub": "managed-admin", "authorized_systems": ["PMS"], "roles": ["pms.general_user"],
        }
        self.expire_recheck()
        self.assertEqual(self.session().json()["user"]["roles"], ["General User"])
        user.refresh_from_db()
        self.assertFalse(user.is_staff)

        self.userinfo["roles"] = ["eid.system_administrator"]
        self.expire_recheck()
        self.assertFalse(self.session().json()["authenticated"])
        self.assertFalse(user.groups.exists())

    def test_existing_manual_links_keep_their_local_roles(self):
        Group.objects.get_or_create(name="General User")
        self.token_claims["roles"] = ["pms.general_user"]
        self.sign_in()
        self.assertEqual(self.session().json()["user"]["roles"], ["Procurement Officer"])

        self.userinfo["roles"] = ["pms.general_user"]
        self.expire_recheck()
        self.assertEqual(self.session().json()["user"]["roles"], ["Procurement Officer"])

    def test_token_for_other_subject_does_not_create_account(self):
        self.token_claims["sub"] = "unlinked"
        self.begin()
        self.assertIn("ssoError=account_not_linked", self.callback()["Location"])
        self.assertFalse(self.session().json()["authenticated"])
        self.assertEqual(get_user_model().objects.count(), 2)

    def test_token_without_pms_access_is_rejected(self):
        self.token_claims["authorized_systems"] = ["EID"]
        self.begin()
        self.assertIn("ssoError=access_denied", self.callback()["Location"])

    def test_missing_id_token_access_claim_uses_userinfo(self):
        del self.token_claims["authorized_systems"]
        self.sign_in()

    def test_userinfo_must_match_verified_subject_and_grant_pms(self):
        del self.token_claims["authorized_systems"]
        for claims, error in (
            ({"sub": "another-user", "authorized_systems": ["PMS"]}, "verification_failed"),
            ({"sub": SUBJECT, "authorized_systems": ["EID"]}, "access_denied"),
        ):
            with self.subTest(error=error):
                self.userinfo = claims
                self.begin()
                self.assertIn(f"ssoError={error}", self.callback()["Location"])
                self.assertFalse(self.session().json()["authenticated"])

    def test_disabling_sso_hides_login_and_ends_an_sso_session(self):
        self.sign_in()
        with override_settings(PMS_SSO_ENABLED=False):
            self.assertEqual(self.client.get("/api/auth/sso/login/").status_code, 404)
            self.assertFalse(self.session().json()["authenticated"])

    def test_removed_access_and_revoked_tokens_end_the_local_session(self):
        for status, claims in (
            (200, {"sub": SUBJECT, "authorized_systems": ["EID"]}),
            (401, {}),
        ):
            with self.subTest(status=status):
                self.sign_in()
                self.expire_recheck()
                self.userinfo_status, self.userinfo = status, claims
                self.assertFalse(self.session().json()["authenticated"])

    def test_provider_outage_denies_access_and_allows_retry(self):
        self.sign_in()
        self.expire_recheck()
        self.userinfo_status = 503
        self.assertEqual(self.session().status_code, 503)
        self.userinfo_status = 200
        self.assertTrue(self.session().json()["authenticated"])

    def test_supplier_password_still_works_and_staff_password_is_rejected(self):
        self.assertEqual(self.password_login("staff", "test-staff-password").status_code, 401)
        result = self.password_login("supplier", "test-supplier-password")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()["user"]["roles"], ["Supplier"])
        self.assertEqual(result.json()["user"]["supplier"]["name"], "Test supplier")

    def test_existing_staff_password_session_cannot_access_pms(self):
        self.client.force_login(self.staff)
        self.assertFalse(self.session().json()["authenticated"])

    def test_link_command_is_idempotent_and_refuses_reassignment(self):
        call_command("link_greenhill_identity", self.staff.pk, SUBJECT)
        with self.assertRaises(CommandError):
            call_command("link_greenhill_identity", self.staff.pk, "different")
        with self.assertRaises(CommandError):
            call_command("link_greenhill_identity", self.supplier_user.pk, "vendor")
