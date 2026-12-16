from authlib.integrations.django_client import OAuth
from django.conf import settings


def register_greenhill(registry):
    registry.register(
        name="greenhill",
        client_id=settings.OIDC_CLIENT_ID,
        client_secret=settings.OIDC_CLIENT_SECRET,
        server_metadata_url=settings.OIDC_DISCOVERY_URL,
        client_kwargs={
            "scope": "openid profile email pms",
            # Auth may be hosted on a separate server; allow for transient
            # network latency during token and signing-key requests.
            "default_timeout": 20,
            "code_challenge_method": "S256",
            "token_endpoint_auth_method": "client_secret_basic",
        },
    )


oauth = OAuth()
register_greenhill(oauth)
