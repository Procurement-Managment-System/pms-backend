"""Observed supplier delivery performance; no invented ratings or sample data."""

import secrets
from collections import Counter
from datetime import date, timedelta
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import check_password, make_password
from django.contrib.auth.models import Group
from django.db import transaction
from django.db.models import Avg, Count, Q
from django.utils import timezone
from rest_framework.exceptions import APIException, ValidationError

from audit.models import AuditLog
from audit.services import record_audit
from configuration.services import organisation_today
from core.email import email_transport_configured, send_procurement_mail as send_mail
from requisitions.models import PurchaseOrder
from .models import (
    Supplier,
    SupplierAccount,
    SupplierFollowUp,
    SupplierOnboardingCode,
)

SUPPLIER_ONBOARDING_CODE_TTL = timedelta(minutes=10)


class SupplierVerificationEmailUnavailable(APIException):
    status_code = 503
    default_detail = "Verification email delivery is unavailable. Try again later or contact support."
    default_code = "verification_email_unavailable"


User = get_user_model()


def procurement_notification_recipients():
    """Everyone who manages procurement (Procurement Officers and administrators)."""
    from shared_auth.grants import PROCUREMENT_MANAGER_PERMISSION, users_with_permission

    return users_with_permission(PROCUREMENT_MANAGER_PERMISSION).distinct()


def get_supplier_for_user(user):
    if not user or not user.is_authenticated or not user.is_active or not user.pk:
        return None
    account = (
        SupplierAccount.objects.select_related("supplier")
        .filter(user_id=user.pk)
        .first()
    )
    return account.supplier if account else None


@transaction.atomic
def create_supplier_user(data, request):
    profile_data = {
        key: value
        for key, value in data.items()
        if key not in {"password", "password_confirm"}
    }
    password = data["password"]
    contact_person = profile_data["contact_person"].strip()
    first_name, _, last_name = contact_person.partition(" ")

    supplier = Supplier.objects.create(
        **profile_data,
        status=Supplier.Status.PENDING,
    )
    user = User.objects.create_user(
        username=f"supplier-{uuid4().hex}",
        email=supplier.email,
        password=password,
        first_name=first_name,
        last_name=last_name,
        phone=supplier.phone,
    )
    user.groups.add(Group.objects.get(name="Supplier"))
    SupplierAccount.objects.create(
        user=user,
        supplier=supplier,
        is_primary=True,
    )
    record_audit(
        action=AuditLog.Action.CREATE,
        module="suppliers",
        request=request,
        instance=supplier,
        details="Supplier self-registration submitted for approval.",
    )
    from notifications.models import NotificationEvent
    from notifications.services import notify_users

    notify_users(
        procurement_notification_recipients(),
        event=NotificationEvent.SUPPLIER_REGISTRATION,
        title="New supplier registration",
        message=f"{supplier.name} submitted supplier registration for review.",
        related=supplier,
        deduplication_key=f"supplier-registration:{supplier.pk}",
    )
    return supplier, user


REGISTRATION_CODE_WORDING = {
    "subject": "Your supplier registration verification code",
    "code_line": "Your supplier registration verification code is",
    "title": "Supplier verification code",
    "purpose": "Enter this code on the supplier registration page to continue.",
}
PASSWORD_RESET_CODE_WORDING = {
    "subject": "Your supplier password reset code",
    "code_line": "Your supplier password reset code is",
    "title": "Supplier password reset code",
    "purpose": "Enter this code on the supplier sign-in page to choose a new password.",
}


def issue_supplier_onboarding_code(email, wording=REGISTRATION_CODE_WORDING):
    """Generate, store and email a one-time supplier verification code."""

    if (
        not settings.DEBUG
        and not settings.TESTING
        and not email_transport_configured()
    ):
        raise SupplierVerificationEmailUnavailable()
    email = email.strip().lower()
    code = f"{secrets.randbelow(1_000_000):06d}"
    with transaction.atomic():
        SupplierOnboardingCode.objects.filter(
            email__iexact=email, is_used=False
        ).update(is_used=True)
        record = SupplierOnboardingCode.objects.create(
            email=email,
            code_hash=make_password(code),
            expires_at=timezone.now() + SUPPLIER_ONBOARDING_CODE_TTL,
        )
    expires_in_minutes = int(SUPPLIER_ONBOARDING_CODE_TTL.total_seconds() // 60)
    try:
        send_mail(
            subject=wording["subject"],
            message=(
                f"{wording['code_line']} {code}. "
                f"It expires in {expires_in_minutes} minutes.\n"
                f"{wording['purpose']}\n"
                "If you did not request this code, you can ignore this email."
            ),
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[email],
            fail_silently=False,
            branding={
                "title": wording["title"],
                "summary": wording["purpose"],
                "code": code,
                "body": f"It expires in {expires_in_minutes} minutes.",
                "footer_note": "If you did not request this code, you can ignore this email.",
            },
        )
    except Exception as exc:
        record.delete()
        raise ValidationError(
            {"detail": "The verification code email could not be sent. Try again."}
        ) from exc
    return record


def verify_supplier_onboarding_code(email, code):
    """Validate and consume the latest unused onboarding code for ``email``."""

    email = email.strip().lower()
    record = (
        SupplierOnboardingCode.objects.filter(email__iexact=email, is_used=False)
        .order_by("-created_at", "-pk")
        .first()
    )
    if record is None:
        raise ValidationError({"code": "Request a verification code first."})
    if record.expires_at <= timezone.now():
        raise ValidationError(
            {"code": "This verification code has expired. Request a new one."}
        )
    if record.attempts >= SupplierOnboardingCode.MAX_ATTEMPTS:
        raise ValidationError(
            {"code": "Too many incorrect attempts. Request a new verification code."}
        )
    if not check_password(code, record.code_hash):
        SupplierOnboardingCode.objects.filter(pk=record.pk).update(
            attempts=record.attempts + 1
        )
        raise ValidationError({"code": "The verification code is incorrect."})
    record.is_used = True
    record.save(update_fields=["is_used"])
    return record


@timezone.override("Africa/Kampala")
def supplier_performance(params):
    today = organisation_today()
    try:
        end = date.fromisoformat(params.get("to") or today.isoformat())
        start = date.fromisoformat(
            params.get("from") or (end - timedelta(days=365)).isoformat()
        )
        supplier_id = int(params["supplier"]) if params.get("supplier") else None
    except (ValueError, TypeError):
        raise ValidationError({"detail": "Use valid dates and a valid supplier."})
    if start > end or end > today or (end - start).days > 731:
        raise ValidationError(
            {
                "detail": "Choose a past or current period of at most two years, with the start before the end."
            }
        )
    if supplier_id is not None and not Supplier.objects.filter(pk=supplier_id).exists():
        raise ValidationError({"supplier": "Choose a registered supplier."})
    orders = (
        PurchaseOrder.objects.filter(
            delivery_status="SENT",
            dispatched_at__date__gte=start,
            dispatched_at__date__lte=end,
        )
        .select_related("supplier", "requisition__delivery")
        .order_by("-dispatched_at", "-pk")
    )
    if supplier_id:
        orders = orders.filter(supplier_id=supplier_id)
    school = params.get("school", "").strip()
    if school and school != "All schools":
        orders = orders.filter(
            Q(requisition__department__campuses__name=school)
            | Q(requisition__department__campus=school)
        ).distinct()
    from stores.models import VendorScore

    scores = VendorScore.objects.filter(receipt__purchase_order_id__in=orders.order_by().values("pk"))
    score_fields = {
        "average_vendor_score": Avg("overall"),
        "scored_receipts": Count("pk"),
    }
    scores_by_supplier = {
        row.pop("supplier_id"): row
        for row in scores.values("supplier_id").annotate(**score_fields)
    }
    outcomes = Counter()
    verification = Counter()
    suppliers, monthly, details = {}, {}, []
    month = start.replace(day=1)
    while month <= end:
        key = month.strftime("%Y-%m")
        monthly[key] = {"month": key, "on_time": 0, "late": 0, "overdue": 0}
        month = date(month.year + (month.month == 12), month.month % 12 + 1, 1)
    for order in orders:
        delivered = getattr(order.requisition, "delivery", None)
        delivered_date = (
            timezone.localdate(delivered.delivered_at) if delivered else None
        )
        if delivered_date and delivered_date > end:
            delivered_date = None
        due = order.expected_delivery_date
        outcome = (
            "no_date"
            if due is None
            else (
                ("on_time" if delivered_date <= due else "late")
                if delivered_date
                else "overdue" if due < end else "awaiting"
            )
        )
        outcomes[outcome] += 1
        dispatch_date = timezone.localdate(order.dispatched_at)
        key = dispatch_date.strftime("%Y-%m")
        if outcome in monthly[key]:
            monthly[key][outcome] += 1
        row = suppliers.setdefault(
            order.supplier_id,
            {
                "id": order.supplier_id,
                "name": order.supplier.name,
                "orders": 0,
                "delivered": 0,
                "on_time": 0,
                "late": 0,
                "overdue": 0,
                "disputed": 0,
            },
        )
        row["orders"] += 1
        if outcome in row:
            row[outcome] += 1
        if delivered_date:
            row["delivered"] += 1
            verification[delivered.verification] += 1
            if delivered.verification == "disputed":
                row["disputed"] += 1
        if len(details) < 100:
            details.append(
                {
                    "id": order.pk,
                    "reference": order.reference,
                    "supplier_id": order.supplier_id,
                    "supplier": order.supplier.name,
                    "dispatched": dispatch_date,
                    "expected": due,
                    "delivered": delivered_date,
                    "outcome": outcome,
                    "verification": delivered.verification if delivered_date else None,
                    "problem": delivered.problem_report if delivered_date else "",
                }
            )
    for row in suppliers.values():
        timed = row["on_time"] + row["late"]
        row["on_time_rate"] = round(100 * row["on_time"] / timed, 1) if timed else None
        row.update(scores_by_supplier.get(row["id"], {"average_vendor_score": None, "scored_receipts": 0}))
    follow_ups = SupplierFollowUp.objects.exclude(status="RESOLVED")
    # Actions are supplier-wide, independently of the selected dispatch cohort/school.
    if supplier_id:
        follow_ups = follow_ups.filter(supplier_id=supplier_id)
    timed = outcomes["on_time"] + outcomes["late"]
    return {
        "from": start,
        "to": end,
        "timezone": "Africa/Kampala",
        "summary": {
            "orders": sum(outcomes.values()),
            "suppliers": len(suppliers),
            "delivered": sum(verification.values()),
            "on_time_rate": (
                round(100 * outcomes["on_time"] / timed, 1) if timed else None
            ),
            "overdue": outcomes["overdue"],
            "disputed": verification["disputed"],
            "open_follow_ups": follow_ups.count(),
            **scores.aggregate(**score_fields),
        },
        "outcomes": [
            {"key": key, "value": outcomes[key]}
            for key in ("on_time", "late", "overdue", "awaiting", "no_date")
        ],
        "verification": [
            {"key": key, "value": verification[key]}
            for key in ("confirmed", "disputed", "pending")
        ],
        "monthly": list(monthly.values()),
        "suppliers": sorted(
            suppliers.values(),
            key=lambda row: (-row["overdue"], -row["disputed"], row["name"]),
        ),
        "orders": details,
    }


def _supplier_password_account(email):
    """The one supplier sign-in account with this email, or ``None``."""
    from shared_auth.sessions import is_supplier_password_user

    matches = list(User.objects.filter(email__iexact=(email or "").strip(), is_active=True)[:2])
    if len(matches) != 1 or not is_supplier_password_user(matches[0]):
        return None
    return matches[0]


def request_supplier_password_reset(email):
    """Email a reset code when ``email`` belongs to a supplier account.

    Staff accounts never qualify. The caller answers the same way either way,
    so the form cannot be used to find out who has a supplier account.
    """
    user = _supplier_password_account(email)
    if user is not None:
        issue_supplier_onboarding_code(user.email, wording=PASSWORD_RESET_CODE_WORDING)


def reset_supplier_password(email, code, password, request=None):
    """Check the emailed code, then give the supplier account a new password."""
    from django.contrib.auth.password_validation import validate_password
    from django.core.exceptions import ValidationError as DjangoValidationError

    user = _supplier_password_account(email)
    if user is None:
        raise ValidationError({"code": "The verification code is incorrect."})
    try:
        validate_password(password, user=user)
    except DjangoValidationError as exc:
        raise ValidationError({"password": exc.messages}) from exc
    verify_supplier_onboarding_code(user.email, code)
    # A new password also signs the supplier out of every existing session.
    user.set_password(password)
    user.save(update_fields=["password"])
    record_audit(action=AuditLog.Action.UPDATE, module="suppliers", request=request, instance=user,
                 details="Supplier reset their password with an emailed code.")
    return user
