"""Award outcome emails to suppliers (UAT 22 Dec, section 6).

In the UAT the award notice reached suppliers only inside the portal, so a
supplier who was not signed in never heard of it. Each supplier who quoted
now also gets an email: the winner, and every unsuccessful bidder. When an
email cannot be sent, Procurement is told in the app so they can contact the
supplier another way.
"""
import logging

from django.conf import settings

from core.email import email_transport_configured, send_procurement_mail

logger = logging.getLogger(__name__)


def supplier_portal_url():
    """Where an emailed supplier signs in: the supplier sign-in page, not the staff home page."""
    return settings.FRONTEND_URL.rstrip("/") + "/supplier/sign-in"


def send_award_outcome_emails(award):
    from notifications.services import notify_users
    from shared_auth.grants import PROCUREMENT_OFFICER_PERMISSION, users_with_permission
    from .models import SupplierQuote

    quotes = SupplierQuote.objects.filter(invitation__solicitation=award.solicitation).select_related(
        "invitation__supplier")
    reference = award.solicitation.reference
    title = award.solicitation.title or award.requisition.title
    failed = []
    for quote in quotes:
        supplier = quote.invitation.supplier
        address = quote.invitation.email or supplier.email
        won = quote.pk == award.winning_quote_id
        subject = f"{reference}: " + ("your quotation was successful" if won else "outcome of your quotation")
        message = (
            f"Your quotation {quote.reference} for {title} was successful. Greenhill will send you the "
            "purchase order or contract to sign. Sign in to the supplier portal to follow it."
            if won else
            f"Thank you for your quotation {quote.reference} for {title}. It was not selected this time. "
            "Sign in to the supplier portal to see your quotations."
        )
        try:
            if not address:
                raise ValueError("The supplier has no email address.")
            if not email_transport_configured():
                raise ValueError("Outgoing email is not configured.")
            sent = send_procurement_mail(subject, message, settings.DEFAULT_FROM_EMAIL, [address],
                fail_silently=False, branding={
                    "title": "Award outcome", "reference": reference,
                    "greeting": f"Hello {supplier.name},", "summary": message,
                    "action_url": supplier_portal_url(), "action_label": "Open the supplier portal",
                })
            if sent != 1:
                raise ValueError("The email server did not accept the message.")
        except Exception as exc:  # noqa: BLE001 - any failure is reported, never raised
            logger.warning("Award email to supplier %s failed: %s", supplier.pk, exc)
            failed.append(f"{supplier.name} ({exc})")
    if failed:
        notify_users(users_with_permission(PROCUREMENT_OFFICER_PERMISSION).distinct(), event="general",
            title="Award emails not sent",
            message=f"{award.reference}: these suppliers did not get the award email: {'; '.join(failed)}. "
                    "Contact them another way.",
            related=award)
    return failed
