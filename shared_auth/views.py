from django.shortcuts import redirect
from django.middleware.csrf import get_token
import logging
from uuid import uuid4

from authlib.integrations.base_client.errors import OAuthError
from django.conf import settings
from django.contrib.auth import get_user_model, login, logout
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.views.decorators.http import require_GET, require_POST
from django.views.decorators.csrf import csrf_protect

from .models import AuthIdentity
from .oauth import oauth

logger = logging.getLogger(__name__)


@require_GET
def login_view(request):
    return oauth.greenhill.authorize_redirect(
        request,
        settings.OIDC_REDIRECT_URI,
    )


@require_GET
def callback_view(request):
    try:
        # Authlib checks the login state and validates the ID token.
        token = oauth.greenhill.authorize_access_token(request)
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
        request,
        user,
        backend='django.contrib.auth.backends.ModelBackend',
    )

    return redirect(settings.FRONTEND_URL)

@require_GET
def session_view(request):
    user = request.user

    return JsonResponse({
        'authenticated': user.is_authenticated,
        'csrfToken': get_token(request),
        'user': {
            'id': str(user.pk),
            'email': user.email,
            'name': user.get_full_name() or user.email,
        } if user.is_authenticated else None,
    })

@require_POST
@csrf_protect
def logout_view(request):
    logout(request)
    return JsonResponse({'authenticated': False})