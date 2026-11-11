import logging
from uuid import uuid4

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
from .oauth import oauth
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
 
        except (OAuthError, ValueError):
            return JsonResponse(
                {'detail': 'Sign-in could not be verified. Start again.'},
                status=400,
            )
        except Exception:
            logger.exception('Shared Auth callback failed')
            return JsonResponse(
                {'detail': 'Authentication service unavailable.'},
                status=502,
            )
 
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
                user = User(
                    username=f'auth_{uuid4().hex}',
                    email=claims.get('email', ''),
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
 
        return Response({
            'authenticated': user.is_authenticated,
            'csrfToken': get_token(request._request),
            'user': {
                'id': str(user.pk),
                'email': user.email,
                'name': user.get_full_name() or user.email,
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
            "Clears the PMS session. Requires the CSRF token from the "
            "session endpoint in the X-CSRFToken header. This does not sign "
            "the user out of the shared Auth service."
        ),
        request=None,
        responses={
            200: LogoutSerializer,
            403: OpenApiResponse(description="CSRF verification failed."),
        },
    )
    def post(self, request):
        logout(request._request)
        return Response({'authenticated': False})
 