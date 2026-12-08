"""Public open-tender links never grant access to restricted sourcing."""
from django.core import signing
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import NotFound

from requisitions.models import Solicitation
from requisitions.sourcing import solicitation_requests

PREFIX = "open-"
SALT = "supplier-public-tender-v1"


def tender_token(solicitation):
    return PREFIX + signing.dumps(solicitation.pk, salt=SALT)


def public_tender(token):
    if not isinstance(token, str) or not token.startswith(PREFIX) or len(token) > 128:
        raise NotFound("This public tender is unavailable.")
    try:
        pk = signing.loads(token[len(PREFIX):], salt=SALT)
    except signing.BadSignature:
        raise NotFound("This public tender is unavailable.") from None
    if type(pk) is not int:
        raise NotFound("This public tender is unavailable.")
    tender = get_object_or_404(
        Solicitation, pk=pk, invitation_mode=Solicitation.InvitationMode.OPEN,
        status=Solicitation.Status.PUBLISHED, kind__in=Solicitation.public_invitation_kinds(),
    )
    if tender.effective_status != "PUBLISHED" or any(r.is_archived for r in solicitation_requests(tender)):
        raise NotFound("This public tender is closed or unavailable.")
    return tender
