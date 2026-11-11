import logging
import secrets
from uuid import uuid4
from urllib.parse import urlencode

from authlib.integrations.base_client.errors import OAuthError
from django.conf import settings
from django.contrib.auth import get_user_model, login, logout
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.middleware.csrf import get_token
from django.shortcuts import redirect
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_protect
from drf_spectacular.utils import (
    OpenApiParameter,
    OpenApiResponse,
    extend_schema,
)
from rest_framework.authentication import SessionAuthentication
from rest_framework.generics import GenericAPIView
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from .models import AuthIdentity
from .models import OAuthTokenSession
from .oauth import oauth
from .token_store import (
    revoke as revoke_tokens,
    safe_error_code,
    session_hash,
    store_tokens,
)
from .serializers import (
    DetailSerializer,
    LogoutSerializer,
    SessionSerializer,
)

logger = logging.getLogger(__name__)


class LoginView(GenericAPIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    serializer_class = DetailSerializer
 
    @extend_schema(
        tags=["AUTH"],
        summary="Start sign-in with the shared Auth service",
        description=(
            "Browser navigation endpoint, not a fetch/XHR call. Redirects the "
            "browser to the shared Auth service login page. Open this URL in "
            "the browser; Swagger's 'Try it out' cannot follow the redirect."
        ),
        request=None,
        responses={
            302: OpenApiResponse(
                description="Redirect to the shared Auth service login page."
            ),
        },
    )
    def get(self, request):
        return oauth.greenhill.authorize_redirect(
            request._request,
            settings.OIDC_REDIRECT_URI,
        )
 
 
class CallbackView(GenericAPIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    serializer_class = DetailSerializer
 
    @extend_schema(
        tags=["AUTH"],
        summary="Shared Auth service callback",
        description=(
            "Browser navigation endpoint called by the shared Auth service "
            "after sign-in. Verifies the login, finds or creates the PMS user, "
            "starts the Django session and redirects to the frontend. Not "
            "meant to be called manually."
        ),
        request=None,
        parameters=[
            OpenApiParameter(
                name="code",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Authorization code issued by the Auth service.",
            ),
            OpenApiParameter(
                name="state",
                type=str,
                location=OpenApiParameter.QUERY,
                description="State value used to protect against forged callbacks.",
            ),
        ],
        responses={
            302: OpenApiResponse(
                description="Signed in. Redirects to the PMS frontend."
            ),
            400: OpenApiResponse(
                response=DetailSerializer,
                description="Sign-in could not be verified. Start again.",
            ),
            403: OpenApiResponse(
                response=DetailSerializer,
                description="Your PMS account is inactive.",
            ),
            502: OpenApiResponse(
                response=DetailSerializer,
                description="Authentication service unavailable.",
            ),
        },
    )
    def get(self, request):
        django_request = request._request
 
        try:
            # Authlib checks the login state and validates the ID token.
            token = oauth.greenhill.authorize_access_token(django_request)
            claims = token.get('userinfo')
 
            if not claims or not claims.get('sub'):
                raise ValueError('Missing verified user identity.')
 
            issuer = settings.OIDC_ISSUER.rstrip('/')
 
            if claims.get('iss') != issuer:
                raise ValueError('Unexpected identity issuer.')

            userinfo = oauth.greenhill.userinfo(token=token)
            if not userinfo or str(userinfo.get('sub')) != str(claims['sub']):
                raise ValueError('UserInfo identity did not match the ID token.')
            claims = {**dict(claims), **dict(userinfo)}
 
        except OAuthError as exc:
            logger.warning(
                'Shared Auth rejected PMS callback (error=%s)',
                safe_error_code(getattr(exc, 'error', 'unknown_error')),
            )
            if getattr(exc, 'error', '') == 'access_denied':
                return redirect(settings.FRONTEND_URL.rstrip('/') + '/no-access')
            return JsonResponse(
                {'detail': 'Sign-in could not be verified. Start again.'},
                status=400,
            )
        except ValueError:
            logger.warning('Shared Auth callback validation failed')
            return JsonResponse(
                {'detail': 'Sign-in could not be verified. Start again.'},
                status=400,
            )
        except Exception:
            logger.error('Shared Auth callback failed')
            return JsonResponse(
                {'detail': 'Authentication service unavailable.'},
                status=502,
            )

        authorized_systems = claims.get('authorized_systems') or []
        if isinstance(authorized_systems, str):
            authorized_systems = authorized_systems.split()
        if 'procurement' not in authorized_systems:
            return redirect(settings.FRONTEND_URL.rstrip('/') + '/no-access')
 
        User = get_user_model()
 
        with transaction.atomic():
            identity = (
                AuthIdentity.objects.select_related('user')
                .filter(issuer=issuer, subject=str(claims['sub']))
                .first()
            )
 
            if identity:
                user = identity.user
            else:
                email = (claims.get('email') or '').strip()
                user = User.objects.filter(email__iexact=email).first() if email else None
                if user is None:
                    user = User(
                        username=f'auth_{uuid4().hex}',
                        email=email,
                        first_name=claims.get('given_name', ''),
                        last_name=claims.get('family_name', ''),
                    )
                    user.set_unusable_password()
                    user.save()
 
                AuthIdentity.objects.create(
                    user=user,
                    issuer=issuer,
                    subject=str(claims['sub']),
                )
 
        if not user.is_active:
            return JsonResponse(
                {'detail': 'Your PMS account is inactive.'},
                status=403,
            )
 
        login(
            django_request,
            user,
            backend='django.contrib.auth.backends.ModelBackend',
        )

        if settings.PMS_BFF_SESSIONS:
            django_request.session.set_expiry(settings.PMS_SESSION_MAX_AGE)
            django_request.session.save()
            existing = OAuthTokenSession.objects.filter(
                session_key_hash=session_hash(django_request.session.session_key),
            ).first()
            store_tokens(
                django_request.session.session_key,
                user,
                token,
                record=existing,
            )
 
        return redirect(settings.FRONTEND_URL)
 
 
class SessionView(GenericAPIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [AllowAny]
    serializer_class = SessionSerializer
 
    @extend_schema(
        tags=["AUTH"],
        summary="Get the current session",
        description=(
            "Tells the frontend whether the user is signed in, returns the "
            "basic user info (or null) and a CSRF token to send as "
            "X-CSRFToken on later POST requests."
        ),
        responses={200: SessionSerializer},
    )
    def get(self, request):
        user = request.user
        roles = list(user.groups.values_list('name', flat=True)) if user.is_authenticated else []
 
        return Response({
            'authenticated': user.is_authenticated,
            'csrfToken': get_token(request._request),
            'user': {
                'id': str(user.pk),
                'email': user.email,
                'name': user.get_full_name() or user.email,
                'roles': roles,
                'permissions': list(user.get_all_permissions()),
            } if user.is_authenticated else None,
        })
 
 
@method_decorator(csrf_protect, name='dispatch')
class LogoutView(GenericAPIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [AllowAny]
    serializer_class = LogoutSerializer
 
    @extend_schema(
        tags=["AUTH"],
        summary="Sign out of PMS",
        description=(
            "Requires the CSRF token from the session endpoint in the "
            "X-CSRFToken header. With BFF sessions enabled, revokes the "
            "stored OAuth tokens and returns the GreenHill Auth end-session "
            "URL for the browser to follow."
        ),
        request=None,
        responses={
            200: LogoutSerializer,
            403: OpenApiResponse(description="CSRF verification failed."),
        },
    )
    def post(self, request):
        django_request = request._request
        if settings.PMS_BFF_SESSIONS and django_request.session.session_key:
            key_hash = session_hash(django_request.session.session_key)
            record = OAuthTokenSession.objects.filter(session_key_hash=key_hash).first()
            if record:
                tokens = revoke_tokens(record)
                record.delete()
                query = urlencode({
                    'id_token_hint': tokens['id_token'],
                    'client_id': settings.OIDC_CLIENT_ID,
                    'post_logout_redirect_uri': settings.PMS_POST_LOGOUT_REDIRECT_URI,
                    'state': secrets.token_urlsafe(32),
                })
                logout(django_request)
                return Response({
                    'authenticated': False,
                    'logoutUrl': f"{settings.OIDC_ISSUER.rstrip('/')}/logout/?{query}",
                })
        logout(django_request)
        return Response({'authenticated': False})
 
