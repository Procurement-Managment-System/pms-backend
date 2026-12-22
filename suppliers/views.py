from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.http import FileResponse
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import generics, status
from rest_framework.exceptions import APIException, NotFound, ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from audit.models import AuditLog
from audit.services import audited_create, audited_update, diff, record_audit, snapshot
from core.permissions import (
    AuditorReadOnly,
    CanAccessProcurement,
    IsActiveSupplier,
    IsSupplier,
    IsAdminOrReadOnly,
    IsNotSupplier,
    IsSystemAdmin,
)

from .models import Supplier, SupplierAccount, SupplierDocument, SupplierFollowUp
from .serializers import (
    FrontendSupplierSerializer,
    SupplierProfileSerializer,
    SupplierRejectSerializer,
    SupplierOnboardingRequestSerializer,
    SupplierOnboardingVerifySerializer,
    SupplierPasswordResetConfirmSerializer,
    SupplierPasswordResetRequestSerializer,
    SupplierAccountLinkRequestSerializer,
    SupplierAccountSerializer,
    SupplierErrorSerializer,
    SupplierPageSerializer,
    SupplierSerializer,
    SupplierFollowUpSerializer,
    SupplierDocumentUploadSerializer,
    SupplierDocumentSerializer,
    SupplierDocumentReviewSerializer,
)
from .registration_invitations import register_invited_supplier, require_invitation
from .registration_rfq import deliver_registered_supplier_rfqs
from .services import (
    request_supplier_password_reset,
    reset_supplier_password,
    create_supplier_user,
    issue_supplier_onboarding_code,
    verify_supplier_onboarding_code,
)
User = get_user_model()

from requisitions.serializers import (
    PurchaseOrderAcknowledgeSerializer,
    PurchaseOrderDisputeSerializer,
    SupplierPurchaseOrderSerializer,
    SupplierRFQSerializer,
    SolicitationClarificationSerializer,
    SolicitationClarificationQuestionSerializer,
    SolicitationClarificationResponseSerializer,
    SupplierQuoteSerializer,
    SupplierQuoteAttachmentUploadSerializer,
    SupplierQuotationSerializer,
    AwardSerializer,
    PurchaseOrderDeliveryUpdateSerializer,
)
from requisitions.negotiations import SupplierQuoteNegotiationView


class PurchaseOrderConflict(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "The purchase order state conflicts with this action."


class SupplierRegistrationView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "supplier_registration"

    @extend_schema(
        tags=["SUPPLIERS"],
        summary="Retired direct supplier registration endpoint",
        responses={410: OpenApiTypes.OBJECT},
    )
    def post(self, request):
        return Response(
            {
                "detail": (
                    "Direct supplier registration is no longer available. "
                    "Request an email verification code instead."
                )
            },
            status=status.HTTP_410_GONE,
        )


class SupplierOnboardingRequestCodeView(APIView):
    """Email a one-time code so a supplier can start onboarding."""

    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "supplier_registration"

    @extend_schema(
        tags=["SUPPLIERS"],
        summary="Request a supplier onboarding verification code",
        request=SupplierOnboardingRequestSerializer,
        responses={
            200: OpenApiTypes.OBJECT,
            400: OpenApiTypes.OBJECT,
            503: OpenApiTypes.OBJECT,
        },
    )
    def post(self, request):
        serializer = SupplierOnboardingRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        from .public_tender import PREFIX, public_tender
        token = serializer.validated_data.get("invitation_token", "")
        if token.startswith(PREFIX):
            public_tender(token)
        elif settings.SUPPLIER_REGISTRATION_INVITATION_REQUIRED:
            require_invitation(serializer.validated_data["invitation_token"], serializer.validated_data["email"])
        issue_supplier_onboarding_code(serializer.validated_data["email"])
        return Response(
            {"detail": "A verification code has been sent to your email."},
            status=status.HTTP_200_OK,
        )


class SupplierPasswordResetRequestView(APIView):
    """Email a supplier a code to choose a new password."""

    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "supplier_registration"

    @extend_schema(tags=["SUPPLIERS"], summary="Request a supplier password reset code",
                   request=SupplierPasswordResetRequestSerializer, responses={200: OpenApiTypes.OBJECT})
    def post(self, request):
        serializer = SupplierPasswordResetRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        request_supplier_password_reset(serializer.validated_data["email"])
        # The same answer whether or not the email has a supplier account.
        return Response({"detail": "If this email belongs to a supplier account, a reset code has been sent to it."})


class SupplierPasswordResetConfirmView(APIView):
    """Set a supplier's new password with the emailed code."""

    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "supplier_registration"

    @extend_schema(tags=["SUPPLIERS"], summary="Reset a supplier password with the emailed code",
                   request=SupplierPasswordResetConfirmSerializer, responses={200: OpenApiTypes.OBJECT})
    def post(self, request):
        serializer = SupplierPasswordResetConfirmSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        reset_supplier_password(data["email"], data["code"], data["password"], request=request)
        return Response({"detail": "Your password has been changed. Sign in with your new password."})


class SupplierOnboardingVerifyView(APIView):
    """Confirm the emailed code and create the pending supplier account."""

    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "supplier_registration"

    @extend_schema(
        tags=["SUPPLIERS"],
        summary="Verify the code and complete supplier registration",
        request=SupplierOnboardingVerifySerializer,
        responses={
            201: SupplierProfileSerializer,
            400: OpenApiTypes.OBJECT,
        },
    )
    def post(self, request):
        serializer = SupplierOnboardingVerifySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        code = data.pop("code")
        token = data.pop("invitation_token", None)
        from .public_tender import PREFIX, public_tender
        if token and token.startswith(PREFIX):
            from hashlib import sha256
            from secrets import token_urlsafe
            from .models import SupplierRegistrationInvitation
            public_tender(token)
            verify_supplier_onboarding_code(data["email"], code)
            with transaction.atomic():
                tender = public_tender(token)
                supplier, _ = create_supplier_user(data, request)
                SupplierRegistrationInvitation.objects.create(
                    email=supplier.email, token_hash=sha256(token_urlsafe(32).encode()).hexdigest(),
                    invited_by=tender.published_by, solicitation=tender,
                    status=SupplierRegistrationInvitation.Status.REGISTERED,
                    registered_supplier=supplier, expires_at=tender.closing_at,
                )
        elif settings.SUPPLIER_REGISTRATION_INVITATION_REQUIRED:
            supplier, _ = register_invited_supplier(token, code, data, request)
        else:
            verify_supplier_onboarding_code(data["email"], code)
            supplier, _ = create_supplier_user(data, request)
        return Response(
            SupplierProfileSerializer(supplier).data,
            status=status.HTTP_201_CREATED,
        )


class SupplierProfileView(APIView):
    permission_classes = [IsSupplier]

    @extend_schema(
        tags=["SUPPLIERS"],
        summary="Retrieve the current supplier profile",
        responses={200: SupplierProfileSerializer},
    )
    def get(self, request):
        return Response(SupplierProfileSerializer(request.supplier).data)

    @extend_schema(
        tags=["SUPPLIERS"],
        summary="Update the current supplier profile",
        request=SupplierProfileSerializer,
        responses={200: SupplierProfileSerializer, 400: OpenApiTypes.OBJECT},
    )
    def patch(self, request):
        serializer = SupplierProfileSerializer(
            request.supplier,
            data=request.data,
            partial=True,
        )
        serializer.is_valid(raise_exception=True)
        audited_update(
            serializer,
            request,
            "suppliers",
            notify=False,
            updated_by=request.user,
        )
        return Response(serializer.data, status=status.HTTP_200_OK)


class SupplierPublicTenderClaimView(APIView):
    permission_classes = [IsActiveSupplier]

    @transaction.atomic
    def post(self, request):
        from .public_tender import public_tender
        from requisitions.models import Solicitation, SolicitationInvitation
        tender = public_tender(request.data.get("token", ""))
        tender = Solicitation.objects.select_for_update().get(pk=tender.pk)
        if tender.effective_status != "PUBLISHED":
            raise NotFound("This public tender is closed or unavailable.")
        invitation, _ = SolicitationInvitation.objects.get_or_create(
            solicitation=tender, supplier=request.supplier,
            defaults={"email": request.supplier.email},
        )
        return Response({"invitation_id": invitation.pk})


class SupplierRFQListView(generics.GenericAPIView):
    permission_classes = [IsActiveSupplier]
    serializer_class = SupplierRFQSerializer

    @extend_schema(tags=["SUPPLIER RFQS"], summary="List published RFQs for the current supplier", responses={200: SupplierRFQSerializer(many=True)})
    def get(self, request):
        from requisitions.models import SolicitationInvitation
        from requisitions.sourcing_documents import document_data
        from requisitions.models import SupplierQuote

        invitations = (
            SolicitationInvitation.objects.select_related("solicitation")
            .filter(supplier=request.supplier, solicitation__status="PUBLISHED")
            .order_by("-solicitation__published_at", "-pk")
        )
        data = []
        for invitation in invitations:
            solicitation = invitation.solicitation
            document = document_data(solicitation)
            quote = getattr(invitation, "quote", None)
            data.append({
                "invitation_id": invitation.pk,
                "reference": solicitation.reference,
                "title": document["title"],
                "kind": solicitation.kind,
                "kind_display": solicitation.get_kind_display(),
                "closing_at": solicitation.closing_at,
                "effective_status": solicitation.effective_status,
                "quote_status": quote.status if quote else None,
                "items": [item for lot in document["lots"] for item in lot["items"]],
                "lots": document["lots"],
                "attachments": [
                    {
                        "id": attachment["id"],
                        "name": attachment["name"],
                        "download_url": reverse(
                            "supplier-solicitation-document" if False else "supplier-solicitation-attachment",
                            args=[invitation.token, attachment["id"]],
                        ),
                    }
                    for lot in document["lots"]
                    for attachment in lot["attachments"]
                ],
            })
        return Response(SupplierRFQSerializer(data, many=True).data)


class SupplierQuotationListView(generics.GenericAPIView):
    permission_classes = [IsActiveSupplier]
    serializer_class = SupplierQuotationSerializer

    @extend_schema(tags=["SUPPLIER QUOTATIONS"], summary="List current supplier quotations", responses={200: SupplierQuotationSerializer(many=True)})
    def get(self, request):
        from requisitions.models import SupplierQuote
        quotes = SupplierQuote.objects.filter(
            invitation__supplier=request.supplier,
        ).select_related("invitation__solicitation").prefetch_related("status_changes", "attachments", "lines", "negotiations__created_by").order_by("-submitted_at")
        return Response(SupplierQuotationSerializer(quotes, many=True).data)


class SupplierQuotationDetailView(generics.GenericAPIView):
    permission_classes = [IsActiveSupplier]
    serializer_class = SupplierQuotationSerializer

    @extend_schema(tags=["SUPPLIER QUOTATIONS"], summary="Retrieve an owned quotation", responses={200: SupplierQuotationSerializer, 404: SupplierErrorSerializer})
    def get(self, request, pk):
        from requisitions.models import SupplierQuote
        try:
            quote = SupplierQuote.objects.select_related("invitation__solicitation").prefetch_related("status_changes", "attachments", "lines", "negotiations__created_by").get(
                pk=pk,
                invitation__supplier=request.supplier,
            )
        except SupplierQuote.DoesNotExist:
            raise NotFound("Quotation not found.")
        return Response(SupplierQuotationSerializer(quote).data)


def _non_winning_award(award):
    return {
        "id": award.pk,
        "reference": award.reference,
        "status": award.status,
        "finalized_at": award.finalized_at,
        "outcome": "NOT_SELECTED",
    }


class SupplierAwardListView(generics.GenericAPIView):
    permission_classes = [IsActiveSupplier]
    serializer_class = AwardSerializer

    @extend_schema(tags=["SUPPLIER AWARDS"], summary="List visible awards for the current supplier", responses={200: AwardSerializer(many=True)})
    def get(self, request):
        from requisitions.models import Award
        awards = Award.objects.filter(
            status=Award.Status.FINALIZED,
        ).filter(
            Q(winning_quote__invitation__supplier=request.supplier)
            | Q(solicitation__invitations__supplier=request.supplier)
        ).distinct()
        visible = []
        for award in awards:
            if award.winning_quote.invitation.supplier_id == request.supplier.pk:
                visible.append(AwardSerializer(award).data)
            elif award.solicitation.invitations.filter(supplier=request.supplier, quote__isnull=False).exists():
                visible.append(_non_winning_award(award))
        return Response(visible)


class SupplierAwardDetailView(generics.GenericAPIView):
    permission_classes = [IsActiveSupplier]
    serializer_class = AwardSerializer

    @extend_schema(tags=["SUPPLIER AWARDS"], summary="Retrieve a visible award", responses={200: AwardSerializer, 404: SupplierErrorSerializer})
    def get(self, request, pk):
        from requisitions.models import Award
        try:
            award = Award.objects.select_related("winning_quote", "solicitation").get(
                pk=pk,
                status=Award.Status.FINALIZED,
            )
        except Award.DoesNotExist:
            raise NotFound("Award not found.")
        is_invited = award.solicitation.invitations.filter(
            supplier=request.supplier,
        ).exists()
        if not is_invited:
            raise NotFound("Award not found.")
        if award.winning_quote.invitation.supplier_id != request.supplier.pk:
            return Response(_non_winning_award(award))
        data = AwardSerializer(award).data
        po = award.purchase_orders.first()
        data["purchase_order"] = (
            {"id": po.pk, "reference": po.reference, "status": po.status}
            if po else None
        )
        return Response(data)


class SupplierRFQDetailView(generics.GenericAPIView):
    permission_classes = [IsActiveSupplier]
    serializer_class = SupplierRFQSerializer

    def get_invitation(self, request, invitation_id):
        from requisitions.models import SolicitationInvitation

        try:
            return SolicitationInvitation.objects.select_related("solicitation").get(
                pk=invitation_id,
                supplier=request.supplier,
                solicitation__status="PUBLISHED",
            )
        except SolicitationInvitation.DoesNotExist:
            raise NotFound("RFQ invitation not found.")

    @extend_schema(tags=["SUPPLIER RFQS"], summary="Retrieve an owned published RFQ", responses={200: SupplierRFQSerializer, 404: SupplierErrorSerializer})
    def get(self, request, invitation_id):
        invitation = self.get_invitation(request, invitation_id)
        from requisitions.sourcing_documents import document_data, proposal_details
        document = document_data(invitation.solicitation)
        data = SupplierRFQSerializer({
            "invitation_id": invitation.pk,
            "reference": invitation.solicitation.reference,
            "title": document["title"],
            "kind": invitation.solicitation.kind,
            "kind_display": invitation.solicitation.get_kind_display(),
            "closing_at": invitation.solicitation.closing_at,
            "effective_status": invitation.solicitation.effective_status,
            "quote_status": getattr(getattr(invitation, "quote", None), "status", None),
            "items": [item for lot in document["lots"] for item in lot["items"]],
            "lots": document["lots"],
            "attachments": [
                {
                    "id": attachment["id"],
                    "name": attachment["name"],
                    "download_url": reverse(
                        "supplier-solicitation-attachment",
                        args=[invitation.token, attachment["id"]],
                    ),
                }
                for lot in document["lots"]
                for attachment in lot["attachments"]
            ],
        }).data
        data.update(proposal_details(document))
        return Response(data)


class SupplierRFQClarificationListView(generics.GenericAPIView):
    permission_classes = [IsActiveSupplier]
    serializer_class = SolicitationClarificationQuestionSerializer

    def get_invitation(self, request, invitation_id):
        from requisitions.models import SolicitationInvitation

        try:
            return SolicitationInvitation.objects.select_related("solicitation").get(
                pk=invitation_id,
                supplier=request.supplier,
                solicitation__status="PUBLISHED",
            )
        except SolicitationInvitation.DoesNotExist:
            raise NotFound("RFQ invitation not found.")

    @extend_schema(tags=["RFQ CLARIFICATIONS"], summary="List visible clarification questions", responses={200: SolicitationClarificationSerializer(many=True)})
    def get(self, request, invitation_id):
        from requisitions.models import SolicitationClarification

        invitation = self.get_invitation(request, invitation_id)
        questions = SolicitationClarification.objects.filter(
            Q(invitation=invitation)
            | Q(solicitation=invitation.solicitation, shared_with_all_invitees=True, published_at__isnull=False)
        ).filter(published_at__isnull=False).exclude(answer="").distinct()
        if self.request.method == "GET":
            own = SolicitationClarification.objects.filter(
                invitation=invitation,
            )
            visible_ids = set(own.values_list("pk", flat=True)) | set(
                questions.values_list("pk", flat=True)
            )
            questions = SolicitationClarification.objects.filter(pk__in=visible_ids)
        return Response(SolicitationClarificationSerializer(questions, many=True).data)

    @extend_schema(tags=["RFQ CLARIFICATIONS"], summary="Ask a supplier clarification question", request=SolicitationClarificationQuestionSerializer, responses={201: SolicitationClarificationSerializer, 400: OpenApiTypes.OBJECT})
    def post(self, request, invitation_id):
        from requisitions.models import SolicitationClarification
        from notifications.models import NotificationEvent
        from notifications.services import notify_user, notify_users

        invitation = self.get_invitation(request, invitation_id)
        solicitation = invitation.solicitation
        if solicitation.effective_status != "PUBLISHED":
            raise ValidationError({"closing_at": "Clarifications are accepted only before the closing time on published RFQs."})
        if solicitation.closing_at <= timezone.now():
            raise ValidationError({"closing_at": "The RFQ closing time has passed."})
        serializer = SolicitationClarificationQuestionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        clarification = SolicitationClarification.objects.create(
            solicitation=solicitation,
            supplier=request.supplier,
            invitation=invitation,
            question=serializer.validated_data["question"],
            asked_by=request.user,
        )
        record_audit(
            action=AuditLog.Action.CREATE,
            module="requisitions",
            request=request,
            instance=clarification,
            details=f"{solicitation.reference} clarification asked.",
        )
        procurement_users = User.objects.filter(is_active=True).filter(
            Q(is_staff=True)
            | Q(is_superuser=True)
            | Q(groups__name__iregex=r"^(procurement|procurement officer|procurement manager)$")
        ).distinct()
        notify_users(
            procurement_users,
            event=NotificationEvent.RFQ_CLARIFICATION_QUESTION,
            title="RFQ clarification asked",
            message=f"{request.supplier.name} asked a question on {solicitation.reference}.",
            related=clarification,
            deduplication_key=f"rfq-clarification-question:{clarification.pk}",
        )
        return Response(SolicitationClarificationSerializer(clarification).data, status=status.HTTP_201_CREATED)


class SupplierRFQQuoteView(generics.GenericAPIView):
    permission_classes = [IsActiveSupplier]
    serializer_class = SupplierQuoteSerializer

    def get_invitation(self, request, invitation_id):
        from requisitions.models import SolicitationInvitation

        try:
            return SolicitationInvitation.objects.select_related("solicitation").get(
                pk=invitation_id,
                supplier=request.supplier,
                solicitation__status="PUBLISHED",
            )
        except SolicitationInvitation.DoesNotExist:
            raise NotFound("RFQ invitation not found.")

    @extend_schema(tags=["SUPPLIER QUOTES"], summary="Submit a structured supplier quote", request=SupplierQuoteSerializer, responses={201: SupplierQuoteSerializer, 400: OpenApiTypes.OBJECT})
    def post(self, request, invitation_id):
        from requisitions.sourcing import submit_supplier_quote

        invitation = self.get_invitation(request, invitation_id)
        serializer = SupplierQuoteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        quote = submit_supplier_quote(invitation, serializer.validated_data, request)
        from notifications.models import NotificationEvent
        from notifications.services import notify_user
        notify_user(
            invitation.solicitation.published_by,
            event=NotificationEvent.SUPPLIER_QUOTE_SUBMITTED,
            title="Supplier quote received",
            message=f"{request.supplier.name} submitted quote {quote.reference} for {invitation.solicitation.reference}.",
            related=quote,
            deduplication_key=f"supplier-quote-submitted:{quote.pk}",
        )
        return Response(SupplierQuoteSerializer(quote).data, status=status.HTTP_201_CREATED)


class SupplierRFQQuoteAttachmentView(generics.GenericAPIView):
    permission_classes = [IsActiveSupplier]
    serializer_class = SupplierQuoteAttachmentUploadSerializer

    @extend_schema(tags=["SUPPLIER QUOTES"], summary="Upload an attachment to a submitted quote", request=SupplierQuoteAttachmentUploadSerializer, responses={201: SupplierQuoteAttachmentUploadSerializer, 400: OpenApiTypes.OBJECT})
    def post(self, request, invitation_id):
        from requisitions.models import SolicitationInvitation, SupplierQuoteAttachment

        try:
            invitation = SolicitationInvitation.objects.select_related("solicitation").get(
                pk=invitation_id,
                supplier=request.supplier,
                solicitation__status="PUBLISHED",
            )
            quote = invitation.quote
        except (SolicitationInvitation.DoesNotExist, SupplierQuoteAttachment.DoesNotExist):
            raise NotFound("Submitted quote not found.")
        except AttributeError:
            raise NotFound("Submitted quote not found.")
        serializer = SupplierQuoteAttachmentUploadSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        attachment = serializer.save(
            quote=quote,
            original_name=request.FILES["file"].name,
        )
        record_audit(
            action=AuditLog.Action.CREATE,
            module="requisitions",
            request=request,
            instance=attachment,
            details=f"Attachment uploaded to supplier quote {quote.reference}.",
        )
        return Response(SupplierQuoteAttachmentUploadSerializer(attachment).data, status=status.HTTP_201_CREATED)


class SupplierDocumentListView(generics.GenericAPIView):
    permission_classes = [IsSupplier]
    serializer_class = SupplierDocumentUploadSerializer

    @extend_schema(tags=["SUPPLIER DOCUMENTS"], summary="List current supplier documents", responses={200: SupplierDocumentSerializer(many=True)})
    def get(self, request):
        documents = SupplierDocument.objects.filter(supplier=request.supplier)
        return Response(SupplierDocumentSerializer(documents, many=True).data)

    @extend_schema(tags=["SUPPLIER DOCUMENTS"], summary="Upload a supplier document", request=SupplierDocumentUploadSerializer, responses={201: SupplierDocumentSerializer, 400: OpenApiTypes.OBJECT})
    def post(self, request):
        serializer = SupplierDocumentUploadSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        document = serializer.save(
            supplier=request.supplier,
            uploaded_by=request.user,
            original_name=request.FILES["file"].name,
        )
        record_audit(
            action=AuditLog.Action.CREATE,
            module="suppliers",
            request=request,
            instance=document,
            details="Supplier compliance document uploaded.",
        )
        return Response(SupplierDocumentSerializer(document).data, status=status.HTTP_201_CREATED)


class SupplierDocumentDetailView(generics.GenericAPIView):
    permission_classes = [IsSupplier]
    serializer_class = SupplierDocumentSerializer

    def get_object(self, request, pk):
        try:
            return SupplierDocument.objects.get(pk=pk, supplier=request.supplier)
        except SupplierDocument.DoesNotExist:
            raise NotFound("Document not found.")

    @extend_schema(tags=["SUPPLIER DOCUMENTS"], summary="Retrieve a supplier document", responses={200: SupplierDocumentSerializer, 404: SupplierErrorSerializer})
    def get(self, request, pk):
        return Response(SupplierDocumentSerializer(self.get_object(request, pk)).data)

    @extend_schema(tags=["SUPPLIER DOCUMENTS"], summary="Delete an unreviewed or rejected supplier document", responses={204: None, 409: OpenApiTypes.OBJECT})
    def delete(self, request, pk):
        document = self.get_object(request, pk)
        if document.status not in {
            SupplierDocument.Status.PENDING_REVIEW,
            SupplierDocument.Status.REJECTED,
        }:
            raise ValidationError({"status": "A reviewed (verified) document cannot be deleted."})
        record_audit(
            action=AuditLog.Action.DELETE,
            module="suppliers",
            request=request,
            instance=document,
            details="Supplier compliance document deleted.",
        )
        document.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class SupplierDocumentDownloadView(generics.GenericAPIView):
    permission_classes = [IsSupplier]
    serializer_class = SupplierDocumentSerializer

    @extend_schema(tags=["SUPPLIER DOCUMENTS"], summary="Download an owned supplier document")
    def get(self, request, pk):
        document = SupplierDocumentDetailView().get_object(request, pk)
        return FileResponse(document.file.open("rb"), as_attachment=True, filename=document.original_name)


class StaffSupplierDocumentListView(generics.GenericAPIView):
    permission_classes = [CanAccessProcurement, AuditorReadOnly]
    serializer_class = SupplierDocumentSerializer

    @extend_schema(tags=["SUPPLIER DOCUMENTS"], summary="List documents for a supplier", responses={200: SupplierDocumentSerializer(many=True)})
    def get(self, request, pk):
        supplier = get_object_or_404(Supplier, pk=pk)
        return Response(SupplierDocumentSerializer(SupplierDocument.objects.filter(supplier=supplier), many=True).data)


class StaffSupplierDocumentDownloadView(generics.GenericAPIView):
    permission_classes = [CanAccessProcurement, AuditorReadOnly]
    serializer_class = SupplierDocumentSerializer

    @extend_schema(tags=["SUPPLIER DOCUMENTS"], summary="Download a supplier document")
    def get(self, request, pk, doc_id):
        document = get_object_or_404(SupplierDocument, pk=doc_id, supplier_id=pk)
        return FileResponse(document.file.open("rb"), as_attachment=True, filename=document.original_name)


class StaffSupplierDocumentReviewView(generics.GenericAPIView):
    permission_classes = [CanAccessProcurement, AuditorReadOnly]
    serializer_class = SupplierDocumentReviewSerializer

    @extend_schema(tags=["SUPPLIER DOCUMENTS"], summary="Verify or reject a supplier document", request=SupplierDocumentReviewSerializer, responses={200: SupplierDocumentSerializer, 400: OpenApiTypes.OBJECT})
    def patch(self, request, pk, doc_id):
        document = get_object_or_404(SupplierDocument.objects.select_for_update(), pk=doc_id, supplier_id=pk)
        serializer = SupplierDocumentReviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        with transaction.atomic():
            before = snapshot(document)
            action = serializer.validated_data["action"]
            document.status = (
                SupplierDocument.Status.VERIFIED
                if action == "verify"
                else SupplierDocument.Status.REJECTED
            )
            document.reviewed_by = request.user
            document.reviewed_at = timezone.now()
            document.review_comment = serializer.validated_data.get("comment", "")
            document.save(update_fields=["status", "reviewed_by", "reviewed_at", "review_comment"])
            record_audit(
                action=AuditLog.Action.UPDATE,
                module="suppliers",
                request=request,
                instance=document,
                details=f"Supplier document {action}d.",
                changes=diff(before, snapshot(document)),
            )
        from notifications.models import NotificationEvent
        from notifications.services import notify_users
        notify_users(
            [account.user for account in document.supplier.accounts.select_related("user").filter(user__is_active=True)],
            event=NotificationEvent.SUPPLIER_DOCUMENT_REVIEWED,
            title="Supplier document reviewed",
            message=f"{document.original_name} was {document.status.lower()}.",
            related=document,
            deduplication_key=f"supplier-document-reviewed:{document.pk}:{document.status}",
        )
        return Response(SupplierDocumentSerializer(document).data)


class SupplierPurchaseOrderListView(generics.GenericAPIView):
    permission_classes = [IsActiveSupplier]
    serializer_class = SupplierPurchaseOrderSerializer

    @extend_schema(
        tags=["SUPPLIER PURCHASE ORDERS"],
        summary="List dispatched purchase orders for the current supplier",
        responses={200: SupplierPurchaseOrderSerializer(many=True)},
    )
    def get(self, request):
        from requisitions.models import PurchaseOrder

        orders = (
            PurchaseOrder.objects.filter(
                supplier=request.supplier,
                delivery_status=PurchaseOrder.DeliveryStatus.SENT,
            )
            .select_related("supplier")
            .order_by("-dispatched_at", "-pk")
        )
        paginator = PageNumberPagination()
        page = paginator.paginate_queryset(orders, request, view=self)
        if page is not None:
            return paginator.get_paginated_response(
                SupplierPurchaseOrderSerializer(page, many=True).data
            )
        return Response(SupplierPurchaseOrderSerializer(orders, many=True).data)


class SupplierPurchaseOrderDetailView(generics.GenericAPIView):
    permission_classes = [IsActiveSupplier]
    serializer_class = SupplierPurchaseOrderSerializer

    def get_object(self, request, pk):
        from requisitions.models import PurchaseOrder

        try:
            return PurchaseOrder.objects.select_related("supplier").get(
                pk=pk,
                supplier=request.supplier,
                delivery_status=PurchaseOrder.DeliveryStatus.SENT,
            )
        except PurchaseOrder.DoesNotExist:
            raise NotFound("Purchase order not found.")

    @extend_schema(
        tags=["SUPPLIER PURCHASE ORDERS"],
        summary="Retrieve a dispatched purchase order for the current supplier",
        responses={200: SupplierPurchaseOrderSerializer, 404: SupplierErrorSerializer},
    )
    def get(self, request, pk):
        order = self.get_object(request, pk)
        return Response(SupplierPurchaseOrderSerializer(order).data)


class SupplierPurchaseOrderAcknowledgeView(generics.GenericAPIView):
    permission_classes = [IsActiveSupplier]
    serializer_class = PurchaseOrderAcknowledgeSerializer

    def get_object(self, request, pk):
        from requisitions.models import PurchaseOrder

        try:
            return PurchaseOrder.objects.select_for_update(of=("self",)).select_related("supplier").get(
                pk=pk,
                supplier=request.supplier,
                delivery_status=PurchaseOrder.DeliveryStatus.SENT,
            )
        except PurchaseOrder.DoesNotExist:
            raise NotFound("Purchase order not found.")

    @extend_schema(
        tags=["SUPPLIER PURCHASE ORDERS"],
        summary="Acknowledge a dispatched purchase order",
        request=PurchaseOrderAcknowledgeSerializer,
        responses={200: SupplierPurchaseOrderSerializer, 409: OpenApiTypes.OBJECT},
    )
    def post(self, request, pk):
        with transaction.atomic():
            order = self.get_object(request, pk)
            form = PurchaseOrderAcknowledgeSerializer(data=request.data)
            form.is_valid(raise_exception=True)
            if order.acknowledged_at:
                raise PurchaseOrderConflict("Purchase Order has already been acknowledged.")
            if order.disputed_at:
                raise PurchaseOrderConflict("A disputed Purchase Order cannot be acknowledged.")
            order.acknowledged_at = timezone.now()
            order.acknowledged_by = request.user
            order.acknowledgement_note = form.validated_data.get("note", "")
            order.save(
                update_fields=[
                    "acknowledged_at",
                    "acknowledged_by",
                    "acknowledgement_note",
                ]
            )
            record_audit(
                action=AuditLog.Action.UPDATE,
                module="requisitions",
                request=request,
                instance=order,
                details=f"{order.reference} acknowledged by supplier.",
                changes={
                    "acknowledged_at": {"from": None, "to": order.acknowledged_at.isoformat()},
                    "acknowledged_by": {"from": None, "to": request.user.pk},
                },
            )
        from notifications.models import NotificationEvent
        from notifications.services import notify_users
        notify_users(
            User.objects.filter(is_active=True).filter(
                Q(is_staff=True)
                | Q(is_superuser=True)
                | Q(groups__name__iregex=r"^(procurement|procurement officer|procurement manager)$")
            ).distinct(),
            event=NotificationEvent.PO_ACKNOWLEDGED,
            title="Purchase Order acknowledged",
            message=f"{order.reference} was acknowledged by {request.supplier.name}.",
            related=order,
            deduplication_key=f"purchase-order-acknowledged:{order.pk}",
        )
        return Response(SupplierPurchaseOrderSerializer(order).data)


class SupplierPurchaseOrderDisputeView(generics.GenericAPIView):
    permission_classes = [IsActiveSupplier]
    serializer_class = PurchaseOrderDisputeSerializer

    def get_object(self, request, pk):
        from requisitions.models import PurchaseOrder

        try:
            return PurchaseOrder.objects.select_for_update(of=("self",)).select_related("supplier").get(
                pk=pk,
                supplier=request.supplier,
                delivery_status=PurchaseOrder.DeliveryStatus.SENT,
            )
        except PurchaseOrder.DoesNotExist:
            raise NotFound("Purchase order not found.")

    @extend_schema(
        tags=["SUPPLIER PURCHASE ORDERS"],
        summary="Dispute a dispatched purchase order",
        request=PurchaseOrderDisputeSerializer,
        responses={200: SupplierPurchaseOrderSerializer, 409: OpenApiTypes.OBJECT},
    )
    def post(self, request, pk):
        with transaction.atomic():
            order = self.get_object(request, pk)
            form = PurchaseOrderDisputeSerializer(data=request.data)
            form.is_valid(raise_exception=True)
            from stores.models import GoodsReceipt

            if order.goods_receipts.filter(status=GoodsReceipt.Status.VERIFIED).exists():
                raise PurchaseOrderConflict("Goods were already received against this Purchase Order.")
            if order.acknowledged_at:
                raise PurchaseOrderConflict("A disputed Purchase Order cannot follow acknowledgement.")
            if order.disputed_at:
                raise PurchaseOrderConflict("Purchase Order has already been disputed.")
            order.disputed_at = timezone.now()
            order.disputed_by = request.user
            order.dispute_reason = form.validated_data["reason"]
            order.save(update_fields=["disputed_at", "disputed_by", "dispute_reason"])
            record_audit(
                action=AuditLog.Action.UPDATE,
                module="requisitions",
                request=request,
                instance=order,
                details=f"{order.reference} disputed by supplier.",
                changes={
                    "disputed_at": {"from": None, "to": order.disputed_at.isoformat()},
                    "dispute_reason": {"from": "", "to": order.dispute_reason},
                },
            )
        from notifications.models import NotificationEvent
        from notifications.services import notify_users
        notify_users(
            User.objects.filter(is_active=True).filter(
                Q(is_staff=True)
                | Q(is_superuser=True)
                | Q(groups__name__iregex=r"^(procurement|procurement officer|procurement manager)$")
            ).distinct(),
            event=NotificationEvent.PO_DISPUTED,
            title="Purchase Order disputed",
            message=f"{order.reference} was disputed by {request.supplier.name}: {order.dispute_reason}",
            related=order,
            deduplication_key=f"purchase-order-disputed:{order.pk}",
        )
        return Response(SupplierPurchaseOrderSerializer(order).data)


class SupplierPurchaseOrderDeliveryUpdateListView(generics.GenericAPIView):
    permission_classes = [IsActiveSupplier]
    serializer_class = PurchaseOrderDeliveryUpdateSerializer

    def get_order(self, request, pk, *, lock=False):
        from requisitions.models import PurchaseOrder
        orders = PurchaseOrder.objects.all()
        if lock:
            orders = orders.select_for_update()
        try:
            order = orders.get(
                pk=pk,
                supplier=request.supplier,
                delivery_status=PurchaseOrder.DeliveryStatus.SENT,
                acknowledged_at__isnull=False,
                disputed_at__isnull=True,
            )
        except PurchaseOrder.DoesNotExist:
            raise NotFound("Acknowledged purchase order not found.")
        if order.receiving_status == PurchaseOrder.ReceivingStatus.RECEIVED:
            raise ValidationError({"purchase_order": "A fully received purchase order cannot be updated."})
        return order

    @extend_schema(tags=["SUPPLIER DELIVERY UPDATES"], summary="List own purchase-order delivery updates", responses={200: PurchaseOrderDeliveryUpdateSerializer(many=True)})
    def get(self, request, pk):
        from requisitions.models import PurchaseOrderDeliveryUpdate
        order = self.get_order(request, pk)
        return Response(PurchaseOrderDeliveryUpdateSerializer(
            PurchaseOrderDeliveryUpdate.objects.filter(purchase_order=order),
            many=True,
        ).data)

    @extend_schema(tags=["SUPPLIER DELIVERY UPDATES"], summary="Append a purchase-order delivery update", request=PurchaseOrderDeliveryUpdateSerializer, responses={201: PurchaseOrderDeliveryUpdateSerializer, 400: OpenApiTypes.OBJECT})
    @transaction.atomic
    def post(self, request, pk):
        from requisitions.models import PurchaseOrderDeliveryUpdate
        order = self.get_order(request, pk, lock=True)
        serializer = PurchaseOrderDeliveryUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        update = serializer.save(purchase_order=order, created_by=request.user)
        record_audit(
            action=AuditLog.Action.CREATE,
            module="requisitions",
            request=request,
            instance=update,
            details=f"{order.reference} delivery update appended.",
        )
        from notifications.models import NotificationEvent
        from notifications.services import notify_users
        recipients = User.objects.filter(is_active=True).filter(
            Q(is_staff=True)
            | Q(is_superuser=True)
            | Q(groups__name__iexact="Store Manager")
            | Q(groups__name__iregex=r"^(procurement|procurement officer|procurement manager)$")
        ).distinct()
        event = (
            NotificationEvent.DELIVERY_DELAYED
            if update.status == PurchaseOrderDeliveryUpdate.Status.DELAYED
            else NotificationEvent.DELIVERY_EXPECTED
        )
        notify_users(
            recipients,
            event=event,
            title=f"Purchase Order {update.status.lower()}",
            message=f"{order.reference} delivery update: {update.status}.",
            related=order,
            deduplication_key=f"po-delivery-update:{update.pk}",
        )
        return Response(PurchaseOrderDeliveryUpdateSerializer(update).data, status=status.HTTP_201_CREATED)


class SupplierApproveView(APIView):
    permission_classes = [CanAccessProcurement, AuditorReadOnly]

    @extend_schema(
        tags=["SUPPLIERS"],
        summary="Approve a pending supplier registration",
        request=None,
        responses={200: SupplierSerializer, 400: OpenApiTypes.OBJECT},
    )
    def post(self, request, pk):
        with transaction.atomic():
            supplier = get_object_or_404(
                Supplier.objects.select_for_update(), pk=pk
            )
            if supplier.status != Supplier.Status.PENDING:
                raise ValidationError(
                    {"status": "Only pending suppliers can be approved."}
                )
            before = snapshot(supplier)
            supplier.status = Supplier.Status.ACTIVE
            supplier.updated_by = request.user
            supplier.save(update_fields=["status", "updated_by", "updated_at"])
            record_audit(
                action=AuditLog.Action.UPDATE,
                module="suppliers",
                request=request,
                instance=supplier,
                details="Approved supplier registration.",
                changes=diff(before, snapshot(supplier)),
            )
        from notifications.models import NotificationEvent
        from notifications.services import notify_users
        linked_users = [account.user for account in supplier.accounts.select_related("user").filter(user__is_active=True)]
        notify_users(
            linked_users,
            event=NotificationEvent.SUPPLIER_APPROVED,
            title="Supplier registration approved",
            message=f"{supplier.name} is now approved and active.",
            related=supplier,
            deduplication_key=f"supplier-approved:{supplier.pk}",
        )
        transaction.on_commit(lambda: deliver_registered_supplier_rfqs(supplier.pk, request), robust=True)
        return Response(SupplierSerializer(supplier).data, status=status.HTTP_200_OK)


class SupplierRejectView(APIView):
    permission_classes = [CanAccessProcurement, AuditorReadOnly]

    @extend_schema(
        tags=["SUPPLIERS"],
        summary="Reject a pending supplier registration",
        request=None,
        responses={200: SupplierSerializer, 400: OpenApiTypes.OBJECT},
    )
    def post(self, request, pk):
        reason_serializer = SupplierRejectSerializer(data=request.data)
        reason_serializer.is_valid(raise_exception=True)
        with transaction.atomic():
            supplier = get_object_or_404(
                Supplier.objects.select_for_update(), pk=pk
            )
            if supplier.status != Supplier.Status.PENDING:
                raise ValidationError(
                    {"status": "Only pending suppliers can be rejected."}
                )
            before = snapshot(supplier)
            supplier.status = Supplier.Status.REJECTED
            supplier.suspension_reason = reason_serializer.validated_data["reason"]
            supplier.rejection_reason = reason_serializer.validated_data["reason"]
            supplier.updated_by = request.user
            supplier.save(update_fields=["status", "suspension_reason", "rejection_reason", "updated_by", "updated_at"])
            record_audit(
                action=AuditLog.Action.UPDATE,
                module="suppliers",
                request=request,
                instance=supplier,
                details="Rejected supplier registration.",
                changes=diff(before, snapshot(supplier)),
            )
        from notifications.models import NotificationEvent
        from notifications.services import notify_users
        linked_users = [account.user for account in supplier.accounts.select_related("user").filter(user__is_active=True)]
        notify_users(
            linked_users,
            event=NotificationEvent.SUPPLIER_REJECTED,
            title="Supplier registration rejected",
            message=f"{supplier.name} registration was rejected. Reason: {supplier.suspension_reason}",
            related=supplier,
            deduplication_key=f"supplier-rejected:{supplier.pk}",
        )
        return Response(SupplierSerializer(supplier).data, status=status.HTTP_200_OK)


class SupplierListCreateView(APIView):
    permission_classes = [CanAccessProcurement, AuditorReadOnly]

    @extend_schema(
        tags=["SUPPLIERS"],
        summary="List suppliers",
        operation_id="supplier_list",
        request=None,
        parameters=[
            OpenApiParameter(
                "search",
                str,
                description="Search name, registration number, email, or contact person.",
            ),
            OpenApiParameter(
                "status",
                str,
                description=(
                    "Filter by PENDING, REJECTED, ACTIVE, INACTIVE, or SUSPENDED."
                ),
            ),
            OpenApiParameter("page", int, description="Page number."),
            OpenApiParameter(
                "page_size", int, description="Number of results per page."
            ),
        ],
        responses={200: SupplierPageSerializer, 400: OpenApiTypes.OBJECT},
    )
    def get(self, request):
        suppliers = Supplier.objects.all()
        search = request.query_params.get("search", "").strip()
        if search:
            suppliers = suppliers.filter(
                Q(name__icontains=search)
                | Q(registration_number__icontains=search)
                | Q(email__icontains=search)
                | Q(contact_person__icontains=search)
            )

        supplier_status = request.query_params.get("status")
        if supplier_status:
            suppliers = suppliers.filter(status=supplier_status)

        paginator = PageNumberPagination()
        paginator.page_size_query_param = "page_size"
        page = paginator.paginate_queryset(suppliers, request, view=self)
        return paginator.get_paginated_response(
            SupplierSerializer(page, many=True).data
        )

    @extend_schema(
        tags=["SUPPLIERS"],
        summary="Retired manual supplier registration",
        operation_id="supplier_create",
        request=None,
        responses={410: SupplierErrorSerializer},
    )
    def post(self, request):
        return Response(
            {
                "detail": (
                    "Suppliers can no longer be registered manually. "
                    "Send a supplier invitation or invite them from an RFQ."
                )
            },
            status=status.HTTP_410_GONE,
        )


class SupplierDetailView(APIView):
    permission_classes = [IsSystemAdmin, AuditorReadOnly]

    def get_object(self, pk):
        try:
            return Supplier.objects.get(pk=pk)
        except Supplier.DoesNotExist:
            raise NotFound()

    @extend_schema(
        tags=["SUPPLIERS"],
        summary="Retrieve a supplier",
        operation_id="supplier_retrieve",
        request=None,
        responses={200: SupplierSerializer, 404: SupplierErrorSerializer},
    )
    def get(self, request, pk):
        supplier = self.get_object(pk)
        return Response(SupplierSerializer(supplier).data, status=status.HTTP_200_OK)

    @extend_schema(
        tags=["SUPPLIERS"],
        summary="Partially update a supplier",
        description="Updates supplier fields. Change status to INACTIVE or SUSPENDED to deactivate a supplier; suppliers are never hard-deleted.",
        operation_id="supplier_partial_update",
        request=SupplierSerializer,
        responses={
            200: SupplierSerializer,
            400: OpenApiTypes.OBJECT,
            404: SupplierErrorSerializer,
        },
    )
    def patch(self, request, pk):
        supplier = self.get_object(pk)
        serializer = SupplierSerializer(supplier, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        user = request.user if request.user.is_authenticated else None
        audited_update(
            serializer,
            request,
            "suppliers",
            notify=False,
            updated_by=user,
        )
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        tags=["SUPPLIERS"],
        summary="Deactivate a supplier",
        request=None,
        responses={200: SupplierSerializer, 404: SupplierErrorSerializer},
    )
    def delete(self, request, pk):
        supplier = self.get_object(pk)
        before = snapshot(supplier)
        supplier.status = Supplier.Status.INACTIVE
        supplier.updated_by = request.user
        supplier.save(update_fields=["status", "updated_by", "updated_at"])
        record_audit(
            action=AuditLog.Action.UPDATE,
            module="suppliers",
            request=request,
            instance=supplier,
            details="Supplier deactivated by system administrator.",
            changes=diff(before, snapshot(supplier)),
        )
        return Response(SupplierSerializer(supplier).data, status=status.HTTP_200_OK)


class SupplierAccountLinkView(APIView):
    permission_classes = [CanAccessProcurement, AuditorReadOnly]

    @extend_schema(
        tags=["SUPPLIERS"],
        request=SupplierAccountLinkRequestSerializer,
        responses={201: SupplierAccountSerializer, 200: SupplierAccountSerializer},
    )
    def post(self, request, pk):
        supplier = get_object_or_404(Supplier, pk=pk)
        form = SupplierAccountLinkRequestSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        user = form.validated_data["user_id"]
        if user.is_staff or user.is_superuser:
            raise ValidationError(
                {"user_id": "Staff and superuser accounts cannot be linked as suppliers."}
            )
        if not user.groups.filter(name__iexact="Supplier").exists():
            raise ValidationError(
                {"user_id": "The user must be assigned to the Supplier group."}
            )
        if user.groups.exclude(name__iexact="Supplier").exists():
            raise ValidationError(
                {"user_id": "A Supplier user cannot also hold an internal role."}
            )

        with transaction.atomic():
            account = (
                SupplierAccount.objects.select_for_update()
                .filter(user=user)
                .first()
            )
            if account and account.supplier_id != supplier.pk:
                raise ValidationError(
                    {"user_id": "Unlink the user from the current supplier first."}
                )
            created = account is None
            before = snapshot(account)
            if created:
                account = SupplierAccount.objects.create(
                    user=user,
                    supplier=supplier,
                    is_primary=form.validated_data["is_primary"],
                )
                action = AuditLog.Action.CREATE
                details = f"Linked supplier user {user.pk} to supplier {supplier.pk}."
            else:
                account.is_primary = form.validated_data["is_primary"]
                account.save(update_fields=["is_primary"])
                action = AuditLog.Action.UPDATE
                details = f"Updated supplier account link for user {user.pk}."
            record_audit(
                action=action,
                module="suppliers",
                request=request,
                instance=account,
                details=details,
                changes=diff(before, snapshot(account)),
            )

        return Response(
            SupplierAccountSerializer(account).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )

    @extend_schema(
        tags=["SUPPLIERS"],
        request=SupplierAccountLinkRequestSerializer,
        responses={204: None},
    )
    def delete(self, request, pk):
        supplier = get_object_or_404(Supplier, pk=pk)
        form = SupplierAccountLinkRequestSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        user = form.validated_data["user_id"]

        with transaction.atomic():
            account = get_object_or_404(
                SupplierAccount.objects.select_for_update(),
                supplier=supplier,
                user=user,
            )
            record_audit(
                action=AuditLog.Action.DELETE,
                module="suppliers",
                request=request,
                instance=account,
                details=f"Unlinked supplier user {user.pk} from supplier {supplier.pk}.",
                changes=snapshot(account),
            )
            account.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class FrontendSupplierListView(generics.ListAPIView):
    permission_classes = [IsAdminOrReadOnly, AuditorReadOnly]
    serializer_class = FrontendSupplierSerializer
    queryset = Supplier.objects.order_by("name", "pk")


class FrontendSupplierDetailView(generics.RetrieveUpdateAPIView):
    permission_classes = [IsAdminOrReadOnly, AuditorReadOnly]
    serializer_class = FrontendSupplierSerializer
    queryset = Supplier.objects.all()
    http_method_names = ["get", "patch", "head", "options"]

    def perform_update(self, serializer):
        user = self.request.user if self.request.user.is_authenticated else None
        audited_update(
            serializer, self.request, "suppliers", notify=False, updated_by=user
        )


class SupplierPerformanceView(APIView):
    permission_classes = [CanAccessProcurement, AuditorReadOnly]

    def get_permissions(self):
        if settings.PMS_OPEN_ACCESS:
            return [IsNotSupplier(), AllowAny()]
        return super().get_permissions()

    @extend_schema(
        tags=["SUPPLIERS"],
        summary="Observed supplier performance",
        responses={200: OpenApiTypes.OBJECT},
    )
    def get(self, request):
        from .services import supplier_performance

        return Response(supplier_performance(request.query_params))


class SupplierFollowUpListView(generics.ListCreateAPIView):
    permission_classes = [CanAccessProcurement, AuditorReadOnly]
    serializer_class = SupplierFollowUpSerializer

    def get_queryset(self):
        from rest_framework.exceptions import ValidationError

        items = SupplierFollowUp.objects.select_related(
            "supplier", "created_by", "updated_by"
        )
        supplier = self.request.query_params.get("supplier")
        if supplier:
            if not supplier.isdecimal() or len(supplier) > 18:
                raise ValidationError({"supplier": "Choose a valid supplier."})
            items = items.filter(supplier_id=int(supplier))
        return items

    def perform_create(self, serializer):
        audited_create(
            serializer,
            self.request,
            "suppliers",
            notify=False,
            created_by=self.request.user,
            updated_by=self.request.user,
        )


class SupplierFollowUpDetailView(generics.RetrieveUpdateAPIView):
    permission_classes = [CanAccessProcurement, AuditorReadOnly]
    serializer_class = SupplierFollowUpSerializer
    queryset = SupplierFollowUp.objects.select_related(
        "supplier", "created_by", "updated_by"
    )
    http_method_names = ["get", "patch", "head", "options"]

    def perform_update(self, serializer):
        audited_update(
            serializer,
            self.request,
            "suppliers",
            notify=False,
            updated_by=self.request.user,
        )

