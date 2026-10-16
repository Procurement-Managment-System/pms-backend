from authlib.integrations.django_client import OAuth
from django.conf import settings

oauth = OAuth()

oauth.register(
    name='greenhill',
    client_id=settings.OIDC_CLIENT_ID,
    client_secret=settings.OIDC_CLIENT_SECRET,
    server_metadata_url=(
        f"{settings.OIDC_ISSUER.rstrip('/')}"
        "/.well-known/openid-configuration/"
    ),
    client_kwargs={
        'scope': 'openid profile email procurement',
        'code_challenge_method': 'S256',
        'token_endpoint_auth_method': 'client_secret_basic',
    },
)