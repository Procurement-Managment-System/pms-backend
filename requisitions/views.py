import mimetypes
import re

from core.read_cache import cached_read
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Prefetch, Q
from django.contrib.auth import get_user_model
from django.shortcuts import get_object_or_404
from django.http import FileResponse
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework import status
from rest_framework import generics
from rest_framework.authentication import SessionAuthentication
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError, APIException
from rest_framework.pagination import PageNumberPagination
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from django.utils import timezone

_OFFICE_DOCUMENT_TYPES = {
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}


class AwardConflict(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "Award state conflicts with this action."

from approvals.models import ApprovalLevel
from audit.models import AuditLog
from audit.services import (
    audited_create,
    audited_delete,
    audited_update,
    diff,
    record_audit,
    snapshot,
)
from configuration.models import FinancialYear, WorkflowRouteStage
from core.permissions import (
    acts_as_admin,
    AuditorReadOnly,
    CanAccessAudit,
    CanAccessFinance,
    CanAccessProcurement,
    CanAccessProcurementOrCFOReadOnly,
    CanManageSupplierAwards,
    FINANCE_ROLE_PATTERN,
    IsInternalUser,
    IsNotAuditor,
    IsNotStoreManager,
    IsRequester,
    IsSystemAdmin,
    IsStoreManager,
    StoreManagerOwnRequisitionOnly,
    is_auditor,
    is_cfo,
)
from shared_auth.grants import (
    FINANCE_REVIEW_PERMISSION,
    PROCUREMENT_OFFICER_PERMISSION,
    has_any_pms_permission,
    users_with_permission,
)
from departments.models import Department, DepartmentMembership
from notifications.services import notify_user, notify_users

from .budget import available_financial_years, default_financial_year, department_budget, holder_department_budget, request_budget, validate_finance_budget
from .budget_holder_scope import holder_visible_requests, limited_to_holder_scope, requests_in_holder_scope
from .finance_escalation_serializers import (
    FinanceBudgetQueueSerializer, FinanceReviewDetailSerializer, FinanceReviewSerializer, finance_review_schema,
)
from .models import FinanceEscalation, PurchaseOrder, Requisition, RequisitionPayment, RequisitionReview, RequisitionAttachment, SingleSourcePurchase, SpecificationDelegation, BidEvaluation, ConflictOfInterestDeclaration, ExternalApprovalLink
from .models import Solicitation, SupplierQuote, Award, SupplierQuoteStatusChange
from .serializers import (
    ApprovalHistorySerializer,
    SingleSourcePurchaseSerializer,
    ExceptionRouteAuthorizationSerializer,
    PaymentConfirmationSerializer,
    PaymentSerializer,
    PaymentConfirmationResponseSerializer,
    PaymentPageSerializer,
    PaymentFilterSerializer,
    DepartmentBudgetSerializer,
    FinanceBudgetValidationSerializer,
    BidEvaluationSerializer,
    ConflictOfInterestDeclarationSerializer,
    ExternalApprovalLinkSerializer,
    ExternalApprovalDecisionSerializer,
    RequisitionAttachmentSerializer,
    RequisitionAttachmentUploadSerializer,
    RequisitionErrorSerializer,
    RequisitionPageSerializer,
    RequisitionRejectSerializer,
    RequisitionReturnForRevisionSerializer,
    RequisitionReviewDetailSerializer,
    RequisitionSerializer,
    RequisitionTrackingSerializer,
    SpecificationDelegationPageSerializer,
    SpecificationDelegationSerializer,
    TechnicalSpecificationSerializer,
    SolicitationSerializer,
    SolicitationPublishSerializer,
    SupplierQuoteSerializer,
    SolicitationQuoteSerializer,
    SupplierSolicitationSerializer,
    RequisitionApproveSerializer,
    FinanceDocumentVerificationSerializer,
    FinanceDocumentDecisionSerializer,
    PurchaseOrderSerializer,
    PurchaseOrderUpdateSerializer,
    StoreManagerPurchaseOrderSerializer,
    SolicitationClarificationSerializer,
    SolicitationClarificationResponseSerializer,
    AwardCreateSerializer,
    AwardSerializer,
    PurchaseOrderDeliveryUpdateSerializer,
)
from .sourcing import close_solicitation_early, ensure_responses_reviewable, save_solicitation, publish_solicitation, retry_invitations, supplier_invitation, submit_supplier_quote
from .negotiations import ensure_quote_negotiations_resolved
from .services import (
    record_single_source_purchase,
    approval_stages,
    approval_access,
    approval_level_for_user,
    approval_limit_reason,
    current_approval_levels,
    current_round_reviews,
    pending_approval_levels,
    approval_request_total,
    authorize_exception_route,
    exception_authorization_valid,
    confirm_completed_payment,
    can_approve_requisition,
    BUDGET_HOLDER_ROLE_PATTERN,
    budget_holder_departments,
    finance_budget_validated,
    is_budget_holder,
    is_budget_holder_level,
    is_department_head_level,
    assigned_reviewer_queue,
    is_finance_level,
    is_finance_user,
    approve_requisition,
    get_approvers,
    is_department_head,
    is_editable,
    notify_delegate_assignment,
    notify_draft_saved,
    notify_draft_updated,
    notify_requester_specifications_returned,
    pending_specification_delegation,
    receive_requisition,
    reject_requisition,
    return_requisition,
    submittable_errors,
    submit_requisition,
)

MODULE = "requisitions"


class SolicitationAccessMixin:
    authentication_classes = [SessionAuthentication]
    permission_classes = [CanAccessProcurementOrCFOReadOnly, AuditorReadOnly]
    serializer_class = SolicitationSerializer
    queryset = Solicitation.objects.annotate(
        has_responses=Exists(SupplierQuote.objects.filter(invitation__solicitation_id=OuterRef("pk"))),
        committee_assigned=Exists(Solicitation.objects.filter(
            pk=OuterRef("pk"), evaluation_committee__assignments__status__in=["INVITED", "OPENED", "IN_PROGRESS", "SUBMITTED"],
        )),
    ).select_related("requisition", "created_by", "published_by", "procurement_rule").prefetch_related("invitations__supplier", "invitations__quote", "request_links__requisition__items__catalogue_item", "request_links__requisition__department", "request_links__requisition__attachments")


@extend_schema_view(
    get=extend_schema(tags=["RFQ / RFP"], summary="List RFQs and RFPs"),
    post=extend_schema(tags=["RFQ / RFP"], summary="Create an RFQ/RFP draft for an approved requisition"),
)
class SolicitationListCreateView(SolicitationAccessMixin, generics.ListCreateAPIView):
    def perform_create(self, serializer):
        save_solicitation(serializer, self.request)


@extend_schema_view(
    get=extend_schema(tags=["RFQ / RFP"], summary="Review an RFQ/RFP and supplier delivery status"),
    put=extend_schema(tags=["RFQ / RFP"], summary="Replace an RFQ/RFP draft"),
    patch=extend_schema(tags=["RFQ / RFP"], summary="Edit an RFQ/RFP draft"),
)
class SolicitationDetailView(SolicitationAccessMixin, generics.RetrieveUpdateAPIView):
    def perform_update(self, serializer):
        save_solicitation(serializer, self.request)

    @transaction.atomic
    def delete(self, request, pk):
        item = get_object_or_404(Solicitation.objects.select_for_update(), pk=pk)
        if item.status != "DRAFT":
            return Response({"detail": "Published documents cannot be discarded."}, status=405)
        if item.created_by_id != request.user.pk and not acts_as_admin(request.user):
            raise PermissionDenied("Only the author or an administrator can discard this draft.")
        record_audit(action=AuditLog.Action.DELETE, module=MODULE, request=request, instance=item, details="Sourcing draft discarded.")
        item.delete()
        return Response(status=204)

    def retrieve(self, request, *args, **kwargs):
        solicitation = self.get_object()
        record_audit(action=AuditLog.Action.VIEW, module=MODULE, request=request, instance=solicitation, details="RFQ/RFP reviewed.")
        return Response(self.get_serializer(solicitation).data)


class SolicitationPublishView(SolicitationAccessMixin, generics.GenericAPIView):
    @extend_schema(
        tags=["RFQ / RFP"], summary="Publish an RFQ/RFP to selected suppliers",
        request=SolicitationPublishSerializer, responses={200: SolicitationSerializer},
        description="Requires an approved request, future closing date and the configured minimum active suppliers. Publication is idempotent. Supplier emails are sent after commit; failed invitations can be retried independently.",
    )
    def post(self, request, pk):
        serializer = SolicitationPublishSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        solicitation = publish_solicitation(self.get_object(), serializer.validated_data["suppliers"], request,
                invitation_mode=serializer.validated_data.get("invitation_mode"))
        return Response(self.get_serializer(solicitation).data)


class SolicitationCloseView(SolicitationAccessMixin, generics.GenericAPIView):
    @extend_schema(
        tags=["RFQ / RFP"], summary="Close an invited RFQ/RFP early", request=None, responses={200: SolicitationSerializer},
        description="Allowed only for a published RFQ/RFP sent to invited suppliers, once every invited supplier has responded.",
    )
    def post(self, request, pk):
        close_solicitation_early(self.get_object(), request)
        return Response(self.get_serializer(self.get_queryset().get(pk=pk)).data)


class SolicitationRetryView(SolicitationAccessMixin, generics.GenericAPIView):
    @extend_schema(tags=["RFQ / RFP"], summary="Retry pending or failed supplier invitations", request=None, responses={200: SolicitationSerializer})
    def post(self, request, pk):
        solicitation = self.get_object()
        retry_invitations(solicitation, request)
        return Response(self.get_serializer(Solicitation.objects.get(pk=pk)).data)


class SolicitationQuotesView(SolicitationAccessMixin, generics.ListAPIView):
    serializer_class = SolicitationQuoteSerializer

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return SupplierQuote.objects.none()
        solicitation = get_object_or_404(Solicitation, pk=self.kwargs["pk"])
        ensure_responses_reviewable(solicitation)
        record_audit(action=AuditLog.Action.VIEW, module=MODULE, request=self.request, instance=solicitation, details="Supplier responses reviewed after closing.")
        return SupplierQuote.objects.filter(invitation__solicitation=solicitation).select_related("invitation__supplier").prefetch_related("lines", "attachments", "negotiations__created_by")


class SupplierSolicitationView(APIView):
    """A private, unguessable invitation grants access only to its own response."""

    authentication_classes = []
    permission_classes = [AllowAny]

    @extend_schema(tags=["RFQ / RFP"], summary="View an invited supplier's RFQ/RFP", responses=SupplierSolicitationSerializer)
    def get(self, request, token):
        invitation = supplier_invitation(token)
        record_audit(action=AuditLog.Action.VIEW, module=MODULE, request=request, instance=invitation.solicitation, details=f"Supplier {invitation.supplier_id} accessed its invitation.")
        data = SupplierSolicitationSerializer(invitation.solicitation).data
        from .sourcing_documents import document_data, proposal_details

        data.update(proposal_details(document_data(invitation.solicitation)))
        data["response_submitted"] = hasattr(invitation, "quote")
        return Response(data)

    @extend_schema(tags=["RFQ / RFP"], summary="Submit one electronic quote before closing", request=SupplierQuoteSerializer, responses={201: SupplierQuoteSerializer})
    def post(self, request, token):
        invitation = supplier_invitation(token)
        serializer = SupplierQuoteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        quote = submit_supplier_quote(invitation, serializer.validated_data, request)
        return Response(SupplierQuoteSerializer(quote).data, status=status.HTTP_201_CREATED)


@extend_schema_view(
    get=extend_schema(tags=["SINGLE SOURCE"], summary="List single-source purchases"),
    post=extend_schema(
        tags=["SINGLE SOURCE"], summary="Record a single-source purchase",
        description=(
            "Procurement officers, procurement managers and administrators may record one immutable "
            "sourcing decision per approved requisition. An active supplier and nonblank justification "
            "are required. Requesters cannot process their own requests. Existing requisition approvals "
            "and supporting documents are reused; no tender is created. The requester is notified "
            "and the action is audited atomically."
        ),
    ),
)
class SingleSourcePurchaseListCreateView(generics.ListCreateAPIView):
    """List sourcing records or record an approved request's direct purchase.

    Existing requisition attachments and approval history remain authoritative.
    Sourcing records are immutable; this endpoint never starts an open tender.
    """

    authentication_classes = [SessionAuthentication]
    permission_classes = [CanAccessProcurement, AuditorReadOnly]
    serializer_class = SingleSourcePurchaseSerializer
    pagination_class = PageNumberPagination
    queryset = SingleSourcePurchase.objects.select_related("requisition", "supplier", "recorded_by")

    def perform_create(self, serializer):
        serializer.instance = record_single_source_purchase(
            request=self.request, **serializer.validated_data,
        )


@extend_schema_view(get=extend_schema(tags=["SINGLE SOURCE"], summary="Review a single-source purchase"))
class SingleSourcePurchaseDetailView(generics.RetrieveAPIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [CanAccessProcurement, AuditorReadOnly]
    serializer_class = SingleSourcePurchaseSerializer
    queryset = SingleSourcePurchase.objects.select_related("requisition", "supplier", "recorded_by")

    def retrieve(self, request, *args, **kwargs):
        purchase = self.get_object()
        record_audit(
            action=AuditLog.Action.VIEW, module=MODULE, request=request,
            instance=purchase, details="Single-source purchase reviewed.",
        )
        return Response(self.get_serializer(purchase).data)


class BidEvaluationListCreateView(generics.ListCreateAPIView):
    """List bid evaluations or create a new one (PROC-05).

    Procurement officers evaluate bids on a requisition and record the
    score, criteria, and award recommendation. Each evaluation is audited
    and the evaluator is recorded automatically.
    """

    authentication_classes = [SessionAuthentication]
    permission_classes = [CanAccessProcurementOrCFOReadOnly, AuditorReadOnly]
    serializer_class = BidEvaluationSerializer
    pagination_class = PageNumberPagination
    queryset = BidEvaluation.objects.select_related(
        "requisition", "evaluated_by",
    )

    @transaction.atomic
    def perform_create(self, serializer):
        from .evaluation_routes import competitive_document, notify_evaluation
        requisition = serializer.validated_data["requisition"]
        solicitation = competitive_document(requisition, serializer.validated_data.get("solicitation"), self.request.user)
        ensure_quote_negotiations_resolved(requisition.pk)
        if serializer.validated_data.get("recommendation") == "review":
            raise ValidationError({"recommendation": "Only a committee can submit split recommendations."})
        quote = serializer.validated_data.get("recommended_quote")
        if quote and (not solicitation or quote.invitation.solicitation_id != solicitation.pk
                      or serializer.validated_data["recommendation"] != "award"):
            raise ValidationError({"recommended_quote": "Choose a quote from this tender for an award recommendation."})
        serializer.save(evaluated_by=self.request.user, solicitation=solicitation)
        notify_evaluation(serializer.instance)
        record_audit(
            action=AuditLog.Action.CREATE, module=MODULE, request=self.request,
            instance=serializer.instance,
            details="Bid evaluation recorded.",
        )
        from .sourcing import transition_quote_status
        from notifications.models import NotificationEvent
        if solicitation:
            for quote in SupplierQuote.objects.filter(invitation__solicitation=solicitation, status=SupplierQuote.Status.SUBMITTED):
                transition_quote_status(quote, SupplierQuote.Status.UNDER_EVALUATION, self.request)
                for account in quote.invitation.supplier.accounts.select_related("user").filter(user__is_active=True):
                    notify_user(
                        account.user, event=NotificationEvent.QUOTATION_STATUS_CHANGED,
                        title="Quotation under evaluation",
                        message=f"{quote.reference} moved to UNDER_EVALUATION.",
                        related=quote, deduplication_key=f"quotation-status:{quote.pk}:UNDER_EVALUATION",
                    )


class BidEvaluationDetailView(generics.RetrieveAPIView):
    """Review a single bid evaluation (PROC-05)."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [CanAccessProcurementOrCFOReadOnly, AuditorReadOnly]
    serializer_class = BidEvaluationSerializer
    queryset = BidEvaluation.objects.select_related("requisition", "evaluated_by")

    def retrieve(self, request, *args, **kwargs):
        evaluation = self.get_object()
        record_audit(
            action=AuditLog.Action.VIEW, module=MODULE, request=request,
            instance=evaluation, details="Bid evaluation reviewed.",
        )
        return Response(self.get_serializer(evaluation).data)


class ConflictOfInterestDeclarationListCreateView(generics.ListCreateAPIView):
    """List COI declarations or create a new one (PROC-05).

    Procurement officers declare any conflict of interest for a requisition
    before evaluating bids. Each declaration is audited and the declarer is
    recorded automatically.
    """

    authentication_classes = [SessionAuthentication]
    permission_classes = [CanAccessProcurement, AuditorReadOnly]
    serializer_class = ConflictOfInterestDeclarationSerializer
    pagination_class = PageNumberPagination
    queryset = ConflictOfInterestDeclaration.objects.select_related(
        "requisition", "declared_by",
    )

    def perform_create(self, serializer):
        serializer.save(declared_by=self.request.user)
        record_audit(
            action=AuditLog.Action.CREATE, module=MODULE, request=self.request,
            instance=serializer.instance,
            details="Conflict of interest declaration recorded.",
        )


@extend_schema_view(get=extend_schema(tags=["PROCUREMENT"], summary="Review a COI declaration"))
class ConflictOfInterestDeclarationDetailView(generics.RetrieveAPIView):
    """Review a single COI declaration (PROC-05)."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [CanAccessProcurement, AuditorReadOnly]
    serializer_class = ConflictOfInterestDeclarationSerializer
    queryset = ConflictOfInterestDeclaration.objects.select_related(
        "requisition", "declared_by",
    )

    def retrieve(self, request, *args, **kwargs):
        declaration = self.get_object()
        record_audit(
            action=AuditLog.Action.VIEW, module=MODULE, request=request,
            instance=declaration, details="COI declaration reviewed.",
        )
        return Response(self.get_serializer(declaration).data)


def current_user(request):
    if request.user.is_authenticated:
        return request.user
    return None


class RequisitionAccessMixin:
    """Scope requisitions to their owner unless the caller is an admin.

    Drafts stay private to their owner, while anything submitted joins the
    shared pool (approval, procurement and delivery all work on it) and must
    show its emergency marking and workflow status.

    A requisition that was returned for revision (DH-006) goes back to its
    requester to be corrected, so it is private to them again until it is
    resubmitted. A rejected request (DH-007) is final and stays visible like
    any other request that was submitted.
    """

    authentication_classes = [SessionAuthentication]

    def get_permissions(self):
        if is_auditor(getattr(self.request, "user", None)):
            return [CanAccessAudit(), AuditorReadOnly()]
        return super().get_permissions()

    def get_queryset(self):
        queryset = Requisition.objects.filter(archived_at__isnull=True).select_related(
            "requester", "department", "school", "current_level", "workflow_route",
            "single_source_purchase__supplier",
        ).prefetch_related("sourcing_document_links__solicitation", "solicitations", "items__catalogue_item", "payments", "attachments")
        user = current_user(self.request)
        if user is None:
            return queryset.none()
        if acts_as_admin(user):
            return queryset
        from .catalogue_workflow_api import can_read
        from core.read_cache import remember
        # Review queues call get_queryset several times in one request.
        catalogue_ids = remember(("readable-catalogue-requests", user.pk), lambda: tuple(
            item.pk for item in queryset.filter(routing_mode='catalogue') if can_read(item, user)))
        original_queryset = queryset
        def include_catalogue(legacy):
            return original_queryset.filter(Q(pk__in=legacy.values('pk')) | Q(pk__in=catalogue_ids))
        queryset = queryset.exclude(routing_mode='catalogue')
        if is_auditor(user):
            # Auditors see every request that has left the requester's draft,
            # including one returned for revision.
            return include_catalogue(queryset.exclude(status=Requisition.Status.DRAFT))
        # A CFO should not receive every submitted request through the shared
        # endpoint before their configured approval stage is reached.
        if (is_cfo(user)
                and not has_any_pms_permission(user, FINANCE_REVIEW_PERMISSION, PROCUREMENT_OFFICER_PERMISSION)):
            pending = queryset.filter(status=Requisition.Status.SUBMITTED).exclude(requester=user)
            eligible = [item.pk for item in pending if approval_level_for_user(user, item) is not None]
            reviewed = RequisitionReview.objects.filter(reviewer=user).values('requisition_id')
            return include_catalogue(queryset.filter(Q(requester=user) | Q(pk__in=eligible) | Q(pk__in=reviewed)))
        queryset = queryset.filter(
            Q(requester=user)
            | ~Q(
                status__in=[
                    Requisition.Status.DRAFT,
                    Requisition.Status.RETURNED_FOR_REVISION,
                ]
            )
        )
        if limited_to_holder_scope(self.request, self):
            # Reads and decisions alike: another school's request does not exist here.
            queryset = holder_visible_requests(queryset, user)
        return include_catalogue(queryset)

    def get_object(self, pk):
        return get_object_or_404(self.get_queryset(), pk=pk)

    def get_locked_object(self, pk):
        """Decision endpoints call this inside their transaction."""
        locked = get_object_or_404(
            self.get_queryset().select_related(None).prefetch_related(None).select_for_update(),
            pk=pk,
        )
        # Recheck visibility after waiting for the lock: a competing return may
        # have made the row private after a scope subquery was evaluated.
        if not self.get_queryset().filter(pk=pk).exists():
            from django.http import Http404
            raise Http404
        return locked


class MyRequisitionAccessMixin(RequisitionAccessMixin):
    """Scope the workspace to its owner (DH-003).

    A Department Head only ever sees and changes their own requests, drafts
    included; administrators can see everything.

    Every active staff member may use these routes, Store Managers included
    (P3); suppliers stay denied.
    """

    permission_classes = [IsRequester]

    def get_queryset(self):
        queryset = super().get_queryset()
        user = current_user(self.request)
        if user is None:
            return queryset.none()
        if acts_as_admin(user):
            return queryset
        return queryset.filter(requester=user)


def _can_decide(user, requisition):
    if requisition.routing_mode == 'catalogue':
        return False
    """Whether ``user`` may approve or reject this requisition.

    Approvers and administrators may decide, but never on their own request.
    """
    if user is None or not user.is_active or user.pk == requisition.requester_id:
        return False
    if requisition.workflow_route_id:
        return can_approve_requisition(user, requisition)
    if len(current_approval_levels(requisition)) > 1:
        return can_approve_requisition(user, requisition)
    if is_budget_holder_level(requisition.current_level):
        return can_approve_requisition(user, requisition)
    if acts_as_admin(user):
        return True
    level = requisition.current_level
    if level is None:
        return False
    return user in get_approvers(level, requisition)


def _can_return(user, requisition):
    if requisition.routing_mode == 'catalogue':
        return False
    """Whether ``user`` may return this requisition for revision."""
    if requisition.status != Requisition.Status.SUBMITTED:
        return False
    if requisition.workflow_route_id:
        return approval_level_for_user(user, requisition) is not None
    if is_department_head_level(approval_level_for_user(user, requisition)):
        return True
    return bool(
        (is_department_head(user, requisition) and not is_delegated_away(user, requisition))
        or is_delegated_department_reviewer(user, requisition)
        or (
            is_budget_holder_level(approval_level_for_user(user, requisition))
        )
    )


def is_delegated_department_reviewer(user, requisition):
    from .services import base_approvers
    level = approval_level_for_user(user, requisition)
    return bool(level and requisition.department_id and requisition.department.head in base_approvers(level, requisition))


def is_delegated_away(user, requisition):
    from approvals.routing import covered_reviewers, request_school
    return user not in covered_reviewers([user], school=request_school(requisition))


def _record_emergency_flag(request, requisition):
    record_audit(
        action=AuditLog.Action.OTHER,
        module=MODULE,
        request=request,
        instance=requisition,
        details="Requisition flagged as an emergency request.",
        changes={
            "is_emergency": {"from": False, "to": True},
            "emergency_justification": {
                "from": "",
                "to": requisition.emergency_justification,
            },
        },
    )


def _reference_number(value, prefix):
    """Return the numeric part of ``PREFIX-00012`` when it is readable."""
    match = re.fullmatch(rf"{prefix}-(\d+)", value, re.IGNORECASE)
    if not match or len(match.group(1)) > 18:
        return None
    return int(match.group(1))


def _requisition_search_q(search):
    """Match a request by title or by any reference printed on its records."""

    query = Q(title__icontains=search)
    text = search.strip()
    if not text:
        return query

    number = _reference_number(text, "REQ")
    if number is not None:
        query |= Q(pk=number)

    number = _reference_number(text, "PO")
    if number is not None:
        query |= Q(purchase_order__pk=number)

    for prefix in ("RFQ", "RFP"):
        number = _reference_number(text, prefix)
        if number is not None:
            query |= Q(solicitations__pk=number, solicitations__kind=prefix) | Q(
                sourcing_document_links__solicitation__pk=number,
                sourcing_document_links__solicitation__kind=prefix,
            )

    match = re.fullmatch(r"GH/(RFQ|RFP)/\d{4}/(\d+)", text, re.IGNORECASE)
    if match and len(match.group(2)) <= 18:
        from .models import QuotationDocument

        document = QuotationDocument.objects.filter(pk=int(match.group(2))).first()
        if document and document.reference.casefold() == text.casefold():
            query |= Q(solicitations__prepared_quotation=document) | Q(
                sourcing_document_links__solicitation__prepared_quotation=document
            )

    query |= (
        Q(solicitations__invitations__quote__reference__iexact=text)
        | Q(sourcing_document_links__solicitation__invitations__quote__reference__iexact=text)
        | Q(awards__reference__iexact=text)
        | Q(purchase_order__goods_receipts__number__iexact=text)
        | Q(invoices__invoice_number__iexact=text)
        | Q(payments__transaction_reference__iexact=text)
    )
    return query


def _list_requisitions(view, request):
    """Apply the list filters and return a paginated response."""

    requisitions = view.get_queryset()

    search = request.query_params.get("search", "").strip()
    if search:
        requisitions = requisitions.filter(_requisition_search_q(search)).distinct()

    requisition_status = request.query_params.get("status", "").strip()
    if requisition_status:
        requisitions = requisitions.filter(status=requisition_status.upper())

    request_type = request.query_params.get("request_type", "").strip()
    if request_type:
        requisitions = requisitions.filter(request_type=request_type.lower())

    is_emergency = request.query_params.get("is_emergency")
    if is_emergency is not None:
        requisitions = requisitions.filter(
            is_emergency=is_emergency.strip().lower() == "true"
        )

    paginator = PageNumberPagination()
    paginator.page_size_query_param = "page_size"
    page = paginator.paginate_queryset(requisitions, request, view=view)
    return paginator.get_paginated_response(
        RequisitionSerializer(page, many=True, context={"request": request}).data
    )


def _requester_departments(user):
    """Only active organisation assignments grant request creation access."""
    departments = Department.objects.filter(is_active=True, activation_pending=False)
    if not user.is_active:
        return departments.none()
    from departments.user_assignments import requester_memberships, valid_requester_membership

    memberships = list(requester_memberships(user))
    if memberships:
        return departments.filter(pk__in=[
            item.department_id for item in memberships if valid_requester_membership(item)
        ])
    return departments.filter(
        Q(head=user)
        | Q(memberships__user=user, memberships__is_active=True, memberships__physical_campus__isnull=True)
        | Q(cost_centers__owner=user, cost_centers__is_active=True,
            cost_centers__activation_pending=False)
    ).distinct()


def _requester_origin(serializer, user):
    data = serializer.validated_data
    instance = serializer.instance
    school = data.get("school", getattr(instance, "school", None))
    department = data.get("department", getattr(instance, "department", None))
    origin_fields = ("section", "shop")
    if not school or not department:
        if any(data.get(field) for field in origin_fields):
            raise ValidationError({"campus": "A section or shop requires a school and department."})
        return dict.fromkeys(origin_fields)

    from departments.user_assignments import requester_memberships, valid_requester_membership

    memberships = list(requester_memberships(user).order_by("-is_primary", "pk"))
    matches = [
        item for item in memberships
        if item.school_id == school.pk and item.department_id == department.pk
        and valid_requester_membership(item)
        and all(
            field not in data or getattr(item, f"{field}_id") == getattr(data[field], "pk", None)
            for field in origin_fields
        )
    ]
    if matches:
        chosen = matches[0]
        if instance and instance.school_id == school.pk and instance.department_id == department.pk:
            chosen = next((item for item in matches if all(
                getattr(item, f"{field}_id") == getattr(instance, f"{field}_id") for field in origin_fields
            )), chosen)
        return {field: getattr(chosen, field) for field in origin_fields}
    if memberships or any(data.get(field) for field in origin_fields):
        raise PermissionDenied("Choose a school, department, section or shop assigned to you.")
    return dict.fromkeys(origin_fields)


def _create_requisition(view, request):
    """Save a draft requisition, audit it and tell the requester (DH-002)."""

    requester = request.user
    if request.data.get('routing_mode') == 'catalogue':
        serializer = RequisitionSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        from .catalogue_workflow import destination_allowed
        data = serializer.validated_data
        if (data.get('school') or data.get('shop')) and not destination_allowed(requester, data.get('school'), data.get('shop'), data.get('section')):
            raise PermissionDenied('Choose a school, shop and section assigned to you.')
        audited_create(serializer, request, MODULE, notify=False, requester=requester)
        return Response(serializer.data, status=201)
    departments = _requester_departments(requester)
    if not departments.exists():
        raise PermissionDenied("Ask your administrator to assign your school and department.")
    serializer = RequisitionSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    department = serializer.validated_data.get("department")
    if department is not None and (
        not departments.filter(pk=department.pk).exists()
    ):
        raise PermissionDenied("Choose your assigned department.")
    requisition = audited_create(
        serializer, request, MODULE, notify=False, requester=requester, **_requester_origin(serializer, requester)
    )
    if requisition.is_emergency:
        _record_emergency_flag(request, requisition)
    notify_draft_saved(requisition)
    return Response(serializer.data, status=status.HTTP_201_CREATED)


def _retrieve_requisition(view, request, pk):
    requisition = view.get_object(pk)
    return Response(
        RequisitionSerializer(requisition, context={"request": request}).data, status=status.HTTP_200_OK
    )


@transaction.atomic
def _update_requisition(view, request, pk):
    """Update a draft or a returned requisition; submitted ones are locked (DH-003)."""

    requisition = view.get_locked_object(pk)
    if requisition.routing_mode == 'catalogue':
        if requisition.requester_id != request.user.pk or requisition.status != 'DRAFT':
            raise PermissionDenied('Only your catalogue draft can be edited here. Correct returned groups through their group endpoint.')
        serializer = RequisitionSerializer(requisition, data=request.data, partial=True, context={'request': request})
        serializer.is_valid(raise_exception=True)
        from .catalogue_workflow import destination_allowed
        data = serializer.validated_data
        school, shop = data.get('school', requisition.school), data.get('shop', requisition.shop)
        section = data.get('section', requisition.section)
        if (school or shop) and not destination_allowed(request.user, school, shop, section):
            raise PermissionDenied('Choose an assigned school, shop and section.')
        audited_update(serializer, request, MODULE, notify=False)
        return Response(serializer.data)
    if not is_editable(requisition):
        raise ValidationError(
            {"detail": "Only draft or returned requisitions can be edited."}
        )
    serializer = RequisitionSerializer(requisition, data=request.data, partial=True)
    serializer.is_valid(raise_exception=True)
    department = serializer.validated_data.get("department")
    if department is not None and (
        not _requester_departments(request.user).filter(pk=department.pk).exists()
    ):
        raise PermissionDenied("Choose your assigned department.")
    was_emergency = requisition.is_emergency
    audited_update(serializer, request, MODULE, notify=False, **_requester_origin(serializer, request.user))
    requisition.refresh_from_db()
    if requisition.is_emergency and not was_emergency:
        _record_emergency_flag(request, requisition)
    notify_draft_updated(requisition)
    return Response(serializer.data, status=status.HTTP_200_OK)


def _submit_requisition(view, request, pk):
    """Submit a complete draft and hand it to the approval workflow (DH-002)."""

    requisition = view.get_object(pk)
    if requisition.routing_mode == 'catalogue':
        from .catalogue_workflow import submit
        requisition = submit(requisition, request.user)
        return Response(RequisitionSerializer(requisition, context={'request': request}).data)

    if not is_editable(requisition):
        return Response(
            {
                "detail": (
                    "Only draft or returned requisitions can be submitted."
                )
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    from .services import apply_emergency_deadline_policy
    apply_emergency_deadline_policy(requisition)
    errors = submittable_errors(requisition)
    if errors:
        return Response(errors, status=status.HTTP_400_BAD_REQUEST)

    before = snapshot(requisition)
    route = submit_requisition(requisition, request=request)
    requisition.refresh_from_db()

    details = (
        "Emergency requisition routed to the expedited approval path."
        if requisition.is_emergency
        else "Requisition submitted."
    )
    if route is not None:
        details = f"{details} Route: {route.name}."
    else:
        details = f"{details} No workflow route is configured."
    record_audit(
        action=AuditLog.Action.OTHER,
        module=MODULE,
        request=request,
        instance=requisition,
        details=details,
        changes=diff(before, snapshot(requisition)),
    )

    return Response(
        RequisitionSerializer(requisition, context={"request": request}).data, status=status.HTTP_200_OK
    )


class RequisitionListCreateView(RequisitionAccessMixin, APIView):
    @extend_schema(
        tags=["REQUISITIONS"],
        summary="List requisitions",
        operation_id="requisition_list",
        request=None,
        parameters=[
            OpenApiParameter("search", str, description="Search the title."),
            OpenApiParameter(
                "status", str, description="Filter by DRAFT or SUBMITTED."
            ),
            OpenApiParameter(
                "request_type",
                str,
                description="Filter by goods or services.",
            ),
            OpenApiParameter(
                "is_emergency",
                bool,
                description="Filter by the emergency flag (true or false).",
            ),
            OpenApiParameter("page", int, description="Page number."),
            OpenApiParameter(
                "page_size", int, description="Number of results per page."
            ),
        ],
        responses={200: RequisitionPageSerializer, 400: OpenApiTypes.OBJECT},
    )
    def get(self, request):
        return _list_requisitions(self, request)

    @extend_schema(
        tags=["REQUISITIONS"],
        summary="Create a requisition",
        description=(
            "Requires an active, signed-in user with an active department assignment. "
            "A selected department must be assigned to the requester. Saves a draft. Partial "
            "data is allowed: only the title is required, and the department, "
            "the request type and the items can be completed before it is "
            "submitted. Flagging it as an emergency request requires a "
            "justification."
        ),
        operation_id="requisition_create",
        request=RequisitionSerializer,
        responses={201: RequisitionSerializer, 400: OpenApiTypes.OBJECT, 403: OpenApiTypes.OBJECT},
    )
    def post(self, request):
        return _create_requisition(self, request)


class RequisitionDetailView(RequisitionAccessMixin, APIView):
    @extend_schema(
        tags=["REQUISITIONS"],
        summary="Retrieve a requisition",
        operation_id="requisition_retrieve",
        request=None,
        responses={200: RequisitionSerializer, 404: RequisitionErrorSerializer},
    )
    def get(self, request, pk):
        return _retrieve_requisition(self, request, pk)

    @extend_schema(
        tags=["REQUISITIONS"],
        summary="Partially update a requisition",
        description="Updates a draft requisition. Submitted requisitions are locked.",
        operation_id="requisition_partial_update",
        request=RequisitionSerializer,
        responses={
            200: RequisitionSerializer,
            400: OpenApiTypes.OBJECT,
            404: RequisitionErrorSerializer,
        },
    )
    def patch(self, request, pk):
        return _update_requisition(self, request, pk)

    @extend_schema(
        tags=["REQUISITIONS"],
        summary="Delete a requisition",
        description="Deletes a draft requisition. Submitted requisitions are locked.",
        operation_id="requisition_delete",
        request=None,
        responses={204: None, 400: OpenApiTypes.OBJECT, 404: RequisitionErrorSerializer},
    )
    def delete(self, request, pk):
        requisition = self.get_object(pk)
        # Only a draft can be thrown away: a request that has been submitted
        # keeps its approval history, even after it was returned (DH-006).
        if requisition.status != Requisition.Status.DRAFT:
            return Response(
                {"detail": "Only draft requisitions can be deleted."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        audited_delete(requisition, request, MODULE)
        return Response(status=status.HTTP_204_NO_CONTENT)


class RequisitionTrackingView(RequisitionAccessMixin, APIView):
    # A requester's own request; Store Managers see only their own (P3).
    permission_classes = [IsRequester, StoreManagerOwnRequisitionOnly]

    @extend_schema(
        tags=["REQUISITIONS"],
        summary="Track a requisition",
        description=(
            "The current status and approval level of a requisition, with every "
            "review decision and comment. When a requisition has been returned, "
            "needs_changes is true and latest_review holds the approver's reason."
        ),
        operation_id="requisition_tracking",
        request=None,
        responses={200: RequisitionTrackingSerializer, 404: RequisitionErrorSerializer},
    )
    def get(self, request, pk):
        requisition = self.get_object(pk)
        return Response(
            RequisitionTrackingSerializer(requisition).data, status=status.HTTP_200_OK
        )


class RequisitionApprovalHistoryView(RequisitionAccessMixin, APIView):
    # A requester's own request; Store Managers see only their own (P3).
    permission_classes = [IsRequester, StoreManagerOwnRequisitionOnly]

    @extend_schema(
        tags=["REQUISITIONS"],
        summary="Get requisition approval history",
        description=(
            "Returns every stage of the approval workflow with where the "
            "request stands (completed, current, rejected, upcoming, not "
            "required or not reached) and the approval actions taken, from "
            "the audit log. Department Heads may view their own "
            "requisitions; administrators may view all requisitions."
        ),
        operation_id="requisition_approval_history",
        request=None,
        responses={200: ApprovalHistorySerializer, 404: RequisitionErrorSerializer},
    )
    def get(self, request, pk):
        requisition = self.get_object(pk)
        user = current_user(request)
        # if user is None or (
        #     not (user.is_staff or user.is_superuser)
        #     and requisition.requester_id != user.pk
        # ):
        
        if user is None or not (
            acts_as_admin(user)
            or requisition.requester_id == user.pk
            or _can_review(user, requisition)
        ):
        
            # Do not disclose whether another request exists.
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)

        level_ids = set()
        audits = list(
            AuditLog.objects.filter(
                module=MODULE,
                object_type="requisitions.Requisition",
                object_id=str(requisition.pk),
            )
            .filter(
                Q(
                    action__in=[
                        AuditLog.Action.APPROVE,
                        AuditLog.Action.RETURN,
                        AuditLog.Action.REJECT,
                    ]
                )
                | Q(
                    action=AuditLog.Action.OTHER,
                    details__icontains="Requisition approved",
                )
                | Q(
                    action=AuditLog.Action.OTHER,
                    details__icontains="Requisition rejected",
                )
                | Q(action=AuditLog.Action.OTHER, details__startswith="Exception route authorized.")
            )
            .select_related("actor")
            .order_by("created_at", "pk")
        )
        for audit in audits:
            stage_id = audit.changes.get("decision_level", {}).get("to", audit.changes.get("current_level", {}).get("from"))
            if stage_id is not None:
                level_ids.add(stage_id)
        stages = {
            level.pk: level.name
            for level in ApprovalLevel.objects.filter(pk__in=level_ids)
        }

        history = []
        for audit in audits:
            stage_id = audit.changes.get("decision_level", {}).get("to", audit.changes.get("current_level", {}).get("from"))
            actor = audit.actor
            action = audit.action
            if action == AuditLog.Action.OTHER and not audit.details.startswith("Exception route authorized."):
                if "requisition approved" in audit.details.lower():
                    action = AuditLog.Action.APPROVE
                elif "requisition rejected" in audit.details.lower():
                    action = AuditLog.Action.REJECT
            history.append(
                {
                    "id": audit.pk,
                    "action": action,
                    "stage": stages.get(stage_id),
                    "stage_id": stage_id,
                    "approver": (
                        actor.get_full_name().strip() or actor.get_username()
                        if actor
                        else None
                    ),
                    "approver_id": actor.pk if actor else None,
                    "details": audit.details,
                    "timestamp": audit.created_at,
                }
            )

        tracking = RequisitionTrackingSerializer(requisition).data
        return Response(
            {
                "requisition": requisition.pk,
                "title": requisition.title,
                "current_stage": (
                    requisition.current_level.name if requisition.current_level else None
                ),
                "pending_approvers": tracking["pending_approvers"],
                "stages": approval_stages(requisition),
                "history": history,
            },
            status=status.HTTP_200_OK,
        )


class RequisitionSubmitView(RequisitionAccessMixin, APIView):
    @extend_schema(
        tags=["REQUISITIONS"],
        summary="Submit a requisition",
        description=(
            "Submits a draft requisition. The draft must be complete: a "
            "department, a request type and at least one matching item with "
            "an estimated cost are required, and an emergency requisition "
            "needs its justification. Emergency requisitions are routed to "
            "the expedited approval path; approvers are notified immediately."
        ),
        operation_id="requisition_submit",
        request=None,
        responses={
            200: RequisitionSerializer,
            400: OpenApiTypes.OBJECT,
            404: RequisitionErrorSerializer,
        },
    )
    def post(self, request, pk):
        return _submit_requisition(self, request, pk)





class RequisitionApproveView(RequisitionAccessMixin, APIView):
    @extend_schema(
        tags=["REQUISITIONS"],
        summary="Approve a requisition",
        description=(
            "Records an approval from the current approver (or an "
            "administrator). Requesters cannot approve their own requests, including "
            "administrators. While approval levels remain, the requisition "
            "stays SUBMITTED and advances in configured route stage order. "
            "Only the assigned department head may approve the department stage; "
            "later stages use their configured role holders. Administrators are "
            "fallback approvers only when no eligible stage approver exists. "
            "The sum of quantity times estimated unit cost must be within the "
            "reviewer's assigned approval level's approval_limit, including for "
            "administrators. A null limit imposes no amount cap. Missing costs, "
            "inactive levels and invalid routes block approval. The requester "
            "and next approver are notified. The final stage sets APPROVED. "
            "Decisions, notifications and audits are recorded atomically; "
            "repeated confirmations cannot repeat a stage. At a Budget Holder "
            "stage the submission-year budget must exist, be open and cover "
            "the total. Approval reserves those funds before advancing; rejected "
            "or returned requests release the reservation. Competing approvals "
            "against the same department balance are serialized. Adjacent required "
            "Finance and Budget Holder stages marked is_parallel accept independent "
            "decisions in either order. Finance must complete its separate budget "
            "validation before approving its branch. Both must approve before "
            "advancing, and the same person cannot approve both branches."
        ),
        operation_id="requisition_approve",
        request=RequisitionApproveSerializer,
        responses={
            200: RequisitionSerializer,
            400: OpenApiTypes.OBJECT,
            403: OpenApiTypes.OBJECT,
            404: RequisitionErrorSerializer,
        },
    )
    @transaction.atomic
    def post(self, request, pk):
        return self.record_decision(request, self.get_locked_object(pk), request.data)

    def record_decision(self, request, requisition, data, *, board_level=None):
        # Validate the optional approval comment.
        form = RequisitionApproveSerializer(data=data)
        form.is_valid(raise_exception=True)
        comment = form.validated_data.get("comment", "")

        if requisition.status != Requisition.Status.SUBMITTED:
            return Response(
                {"detail": "Only submitted requisitions can be approved."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if (
            requisition.current_level is None
            or not requisition.current_level.is_active
        ):
            raise ValidationError(
                {"detail": "An active pending approval level is required."}
            )

        if not exception_authorization_valid(requisition):
            raise ValidationError({
                "workflow_route": (
                    "Exception authorization is missing or no longer matches "
                    "this request and route. Return and resubmit for a fresh authorization."
                )
            })

        user = current_user(request)

        # Resolve the specific approval branch assigned to this reviewer.
        if board_level is None:
            level_before, blocked_reason = approval_access(user, requisition)
            if blocked_reason:
                raise PermissionDenied(blocked_reason)
            from evaluations.board_access import uses_collective_board
            if uses_collective_board(requisition, level_before):
                raise PermissionDenied("Record the decision through the Board voting endpoint.")
        else:
            level_before = board_level

        if level_before is None:
            return Response(
                {"detail": "You are not an approver for this requisition."},
                status=status.HTTP_403_FORBIDDEN,
            )

        # Finance validation applies to the Finance branch.
        if (
            is_finance_level(level_before)
            and not finance_budget_validated(requisition)
        ):
            raise ValidationError({
                "finance_budget_validation": (
                    "Validate the budget before approving this requisition."
                )
            })

        # Enforce the approval limit of the reviewer's assigned branch.
        from .budget_ledger import apply_budget_prices
        apply_budget_prices(requisition, request=request)
        limit_reason = approval_limit_reason(level_before, approval_request_total(requisition))
        if limit_reason:
            raise PermissionDenied(limit_reason)

        before = snapshot(requisition)

        # Record the decision before processing the workflow transition.
        from approvals.routing import covered_assignments, record_cover, request_school
        from .services import base_approvers, excluded_approver_ids
        record_cover(request, requisition, covered_assignments(base_approvers(level_before, requisition),
            school=request_school(requisition),
            excluded=excluded_approver_ids(level_before, requisition)))
        # pending_approval_levels() must see this decision when checking
        # whether all parallel branches have completed.
        RequisitionReview.objects.create(
            requisition=requisition,
            reviewer=user,
            level=level_before,
            decision=RequisitionReview.Decision.APPROVED,
            comment=comment,
        )

        # Process the exact branch approved by this reviewer.
        level = approve_requisition(
            requisition,
            deciding_level=level_before,
            reviewer=user,
        )

        requisition.refresh_from_db()

        details = (
            "Requisition approved."
            if level is None
            else f"Requisition approved. Moved to approval level '{level.name}'."
        )

        audit_details = (
            f"Approval recorded at '{level_before.name}'. {details}"
        )

        if comment.strip():
            audit_details += f" Comment: {comment.strip()}"

        record_audit(
            action=AuditLog.Action.APPROVE,
            module=MODULE,
            request=request,
            instance=requisition,
            details=audit_details,
                        changes={
                **diff(before, snapshot(requisition)),
                "status": {
                    "from": before["status"],
                    "to": requisition.status,
                },
                "decision_level": {
                    "from": None,
                    "to": level_before.pk,
                },
            },
        )

        return Response(
            RequisitionSerializer(
                requisition,
                context={"request": request},
            ).data,
            status=status.HTTP_200_OK,
        )





class RequisitionFinanceBudgetValidationView(RequisitionAccessMixin, APIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAuthenticated, IsInternalUser, IsNotStoreManager, IsNotAuditor]

    @extend_schema(
        tags=["FINANCE"],
        summary="Validate funds for a requisition",
        description=(
            "A Finance approver validates the available department budget for a submitted "
            "request at a Finance approval stage. A successful check reserves the request "
            "amount. An insufficient check is recorded without advancing the request; "
            "Finance may retry after the allocation is corrected. A successful validation "
            "is required before the Finance approval action can proceed."
        ),
        operation_id="requisition_finance_budget_validation",
        request=None,
        responses={
            201: FinanceBudgetValidationSerializer,
            200: FinanceBudgetValidationSerializer,
            400: RequisitionErrorSerializer,
            403: RequisitionErrorSerializer,
            404: RequisitionErrorSerializer,
        },
    )
    @transaction.atomic
    def post(self, request, pk):
        requisition = self.get_locked_object(pk)
        if requisition.status != Requisition.Status.SUBMITTED:
            return Response(
                {"detail": "Only submitted requisitions can be budget-validated."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if requisition.current_level is None or not requisition.current_level.is_active:
            raise ValidationError({"detail": "An active pending approval level is required."})
        if not exception_authorization_valid(requisition):
            raise ValidationError({
                "workflow_route": (
                    "Exception authorization is missing or no longer matches this request and route. "
                    "Return and resubmit for a fresh authorization."
                )
            })
        if not any(is_finance_level(level) for level in pending_approval_levels(requisition)):
            raise ValidationError({
                "detail": "Finance budget validation is only available at a Finance approval stage."
            })

        user = current_user(request)
        if not is_finance_level(approval_level_for_user(user, requisition)):
            return Response(
                {"detail": "You are not the Finance approver for this requisition."},
                status=status.HTTP_403_FORBIDDEN,
            )

        before = snapshot(requisition)
        from .budget_ledger import apply_budget_prices
        apply_budget_prices(requisition, request=request)
        validation, created = validate_finance_budget(requisition, user)
        if created:
            requisition.refresh_from_db()
            changes = diff(before, snapshot(requisition))
            changes["finance_budget_validation"] = {
                "from": None,
                "to": {
                    "id": validation.pk,
                    "financial_year": validation.financial_year_id,
                    "requested_amount": str(validation.requested_amount),
                    "available_amount": (
                        str(validation.available_amount)
                        if validation.available_amount is not None
                        else None
                    ),
                    "is_sufficient": validation.is_sufficient,
                },
            }
            outcome = "passed" if validation.is_sufficient else "found insufficient funds"
            record_audit(
                action=AuditLog.Action.OTHER,
                module=MODULE,
                request=request,
                instance=requisition,
                details=f"Finance budget validation {outcome}. {validation.message}",
                changes=changes,
            )

        return Response(
            FinanceBudgetValidationSerializer(validation).data,
            status=(status.HTTP_201_CREATED if created else status.HTTP_200_OK),
        )


class RequisitionRejectView(RequisitionAccessMixin, APIView):
    @extend_schema(
        tags=["REQUISITIONS"],
        summary="Reject a requisition",
        description=(
            "Rejects a submitted requisition at its current approval stage. An assigned "
            "Budget Holder may use this action when the requested expenditure cannot "
            "be supported by the department-wide budget; individual request items are "
            "not mapped to budget lines. A nonblank reason is required. The request "
            "is marked REJECTED, the decision and reason are recorded in its review "
            "history and audit log, any budget reservation is released, and the "
            "requester is notified. These changes are committed atomically."
        ),
        operation_id="requisition_reject",
        request=RequisitionRejectSerializer,
        responses={
            200: RequisitionSerializer,
            400: OpenApiTypes.OBJECT,
            403: OpenApiTypes.OBJECT,
            404: RequisitionErrorSerializer,
        },
    )
    @transaction.atomic
    def post(self, request, pk):
        return self.record_decision(request, self.get_locked_object(pk), request.data)

    def record_decision(self, request, requisition, data, *, board_level=None):

        if requisition.status != Requisition.Status.SUBMITTED:
            return Response(
                {"detail": "Only submitted requisitions can be rejected."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if board_level is None and not _can_decide(current_user(request), requisition):
            return Response(
                {"detail": "You are not an approver for this requisition."},
                status=status.HTTP_403_FORBIDDEN,
            )

        form = RequisitionRejectSerializer(data=data)
        form.is_valid(raise_exception=True)
        reason = form.validated_data["reason"].strip()

        before = snapshot(requisition)
        level_before = board_level or approval_level_for_user(current_user(request), requisition) or requisition.current_level
        from evaluations.board_access import uses_collective_board
        if board_level is None and uses_collective_board(requisition, level_before):
            raise PermissionDenied("Record the decision through the Board voting endpoint.")
        with transaction.atomic():
            reject_requisition(requisition, reason)
            RequisitionReview.objects.create(
                requisition=requisition,
                reviewer=current_user(request),
                level=level_before,
                decision=RequisitionReview.Decision.REJECTED,
                comment=reason,
            )
        requisition.refresh_from_db()
        record_audit(
            action=AuditLog.Action.REJECT,
            module=MODULE,
            request=request,
            instance=requisition,
            details=(
                f"Requisition rejected at '{level_before.name}'. "
                f"Reason: {reason}"
                if level_before
                else f"Requisition rejected. Reason: {reason}"
            ),
            changes={
                **diff(before, snapshot(requisition)),
                "decision_level": {"from": None, "to": level_before.pk if level_before else None},
            },
        )

        return Response(
            RequisitionSerializer(requisition, context={"request": request}).data, status=status.HTTP_200_OK
        )


class FinanceRequisitionRejectView(RequisitionAccessMixin, APIView):
    """Finance-specific reject decision endpoint (FIN-008).

    Finance rejects a submitted requisition when financial requirements are
    not met. A nonblank reason is required. The request is marked REJECTED,
    the decision and reason are recorded in its review history and audit log,
    any budget reservation is released, and the requester is notified.
    """

    authentication_classes = [SessionAuthentication]
    permission_classes = [CanAccessFinance, AuditorReadOnly]

    @extend_schema(
        tags=["FINANCE"],
        summary="Reject a requisition (Finance)",
        description=(
            "Finance rejects a submitted requisition when financial requirements "
            "are not met. A nonblank reason is required. The request is marked "
            "REJECTED, the decision and reason are recorded in its review history "
            "and audit log, any budget reservation is released, and the requester "
            "is notified. These changes are committed atomically."
        ),
        operation_id="finance_requisition_reject",
        request=RequisitionRejectSerializer,
        responses={
            200: RequisitionSerializer,
            400: OpenApiTypes.OBJECT,
            403: OpenApiTypes.OBJECT,
            404: RequisitionErrorSerializer,
        },
    )
    @transaction.atomic
    def post(self, request, pk):
        requisition = self.get_locked_object(pk)

        if requisition.status != Requisition.Status.SUBMITTED:
            return Response(
                {"detail": "Only submitted requisitions can be rejected."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = current_user(request)
        if user is None or user.pk == requisition.requester_id:
            return Response(
                {"detail": "You cannot reject your own requisition."},
                status=status.HTTP_403_FORBIDDEN,
            )

        level_before = approval_level_for_user(user, requisition)
        if not is_finance_level(level_before):
            return Response({"detail": "You are not the current Finance approver for this requisition."},
                            status=status.HTTP_403_FORBIDDEN)

        form = RequisitionRejectSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        reason = form.validated_data["reason"].strip()

        before = snapshot(requisition)
        with transaction.atomic():
            reject_requisition(requisition, reason)
            RequisitionReview.objects.create(
                requisition=requisition,
                reviewer=user,
                level=level_before,
                decision=RequisitionReview.Decision.REJECTED,
                comment=reason,
            )
        requisition.refresh_from_db()
        record_audit(
            action=AuditLog.Action.REJECT,
            module=MODULE,
            request=request,
            instance=requisition,
            details=(
                f"Requisition rejected at Finance level '{level_before.name}'. "
                f"Reason: {reason}"
            ),
            changes={
                **diff(before, snapshot(requisition)),
                "decision_level": {"from": None, "to": level_before.pk if level_before else None},
            },
        )

        return Response(
            RequisitionSerializer(requisition, context={"request": request}).data, status=status.HTTP_200_OK
        )


class RequisitionReturnView(RequisitionAccessMixin, APIView):
    @extend_schema(
        tags=["REQUISITIONS"],
        summary="Return a requisition for revision",
        description=(
            "Returns a submitted requisition to its requester with a required, "
            "nonblank reason. The department's Head or its assigned active Budget "
            "Holder at the current budget stage may return it, but never their "
            "own request. Approval budget checks do not prevent a return. The "
            "request leaves the approval pool, its reservation is released and "
            "the requester is notified. Status, notification and audit commit "
            "together. The requester can correct and resubmit it through "
            "the normal workflow; the audit retains the reason after resubmission."
        ),
        operation_id="requisition_return",
        request=RequisitionReturnForRevisionSerializer,
        responses={
            200: RequisitionSerializer,
            400: OpenApiTypes.OBJECT,
            403: OpenApiTypes.OBJECT,
            404: RequisitionErrorSerializer,
        },
    )
    @transaction.atomic
    def post(self, request, pk):
        requisition = self.get_locked_object(pk)

        if requisition.status != Requisition.Status.SUBMITTED:
            return Response(
                {
                    "detail": (
                        "Only submitted requisitions can be returned for "
                        "revision."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = current_user(request)
        if not _can_return(user, requisition):
            return Response(
                {
                    "detail": (
                        "Only the Department Head or the assigned current Budget Holder "
                        "can return this requisition for revision."
                    )
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        form = RequisitionReturnForRevisionSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        reason = form.validated_data["reason"]

        before = snapshot(requisition)
        deciding_level = approval_level_for_user(user, requisition) or requisition.current_level
        return_requisition(requisition, reason)
        requisition.refresh_from_db()

        record_audit(
            action=AuditLog.Action.RETURN,
            module=MODULE,
            request=request,
            instance=requisition,
            details=(
                "Requisition returned for revision by the assigned reviewer. "
                f"Reason: {reason}"
            ),
            changes={
                **diff(before, snapshot(requisition)),
                "decision_level": {"from": None, "to": deciding_level.pk if deciding_level else None},
            },
        )

        return Response(
            RequisitionSerializer(requisition, context={"request": request}).data, status=status.HTTP_200_OK
        )


class FinanceRequisitionReturnView(RequisitionAccessMixin, APIView):
    """Finance-specific return decision endpoint (FIN-008).

    Finance returns a submitted requisition for revision when financial
    requirements are not met. A nonblank reason is required. The request is
    marked RETURNED_FOR_REVISION, the reason is recorded, the budget
    reservation is released, and the requester is notified.
    """

    authentication_classes = [SessionAuthentication]
    permission_classes = [CanAccessFinance, AuditorReadOnly]

    @extend_schema(
        tags=["FINANCE"],
        summary="Return a requisition for revision (Finance)",
        description=(
            "Finance returns a submitted requisition for revision when financial "
            "requirements are not met. A nonblank reason is required so the "
            "requester knows what to correct. The request leaves the approval "
            "pool, its reservation is released, and the requester is notified. "
            "Status, notification and audit commit together."
        ),
        operation_id="finance_requisition_return",
        request=RequisitionReturnForRevisionSerializer,
        responses={
            200: RequisitionSerializer,
            400: OpenApiTypes.OBJECT,
            403: OpenApiTypes.OBJECT,
            404: RequisitionErrorSerializer,
        },
    )
    @transaction.atomic
    def post(self, request, pk):
        requisition = self.get_locked_object(pk)

        if requisition.status != Requisition.Status.SUBMITTED:
            return Response(
                {
                    "detail": (
                        "Only submitted requisitions can be returned for "
                        "revision."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = current_user(request)
        if user is None or user.pk == requisition.requester_id:
            return Response(
                {"detail": "You cannot return your own requisition."},
                status=status.HTTP_403_FORBIDDEN,
            )

        level_before = approval_level_for_user(user, requisition)
        if not is_finance_level(level_before):
            return Response({"detail": "You are not the current Finance approver for this requisition."},
                            status=status.HTTP_403_FORBIDDEN)

        form = RequisitionReturnForRevisionSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        reason = form.validated_data["reason"]

        before = snapshot(requisition)
        return_requisition(requisition, reason)
        requisition.refresh_from_db()

        record_audit(
            action=AuditLog.Action.RETURN,
            module=MODULE,
            request=request,
            instance=requisition,
            details=(
                "Requisition returned for revision by Finance. "
                f"Reason: {reason}"
            ),
            changes={**diff(before, snapshot(requisition)),
                     "decision_level": {"from": None, "to": level_before.pk}},
        )

        return Response(
            RequisitionSerializer(requisition, context={"request": request}).data, status=status.HTTP_200_OK
        )


class RequisitionReceiveView(RequisitionAccessMixin, APIView):
    permission_classes = [IsSystemAdmin, AuditorReadOnly]

    @extend_schema(
        tags=["REQUISITIONS"],
        summary="Mark a requisition as received",
        description=(
            "Procurement records that the goods or services for an approved "
            "requisition have been received, which puts the requisition in "
            "line for delivery recording."
        ),
        operation_id="requisition_receive",
        request=None,
        responses={
            200: RequisitionSerializer,
            400: OpenApiTypes.OBJECT,
            403: OpenApiTypes.OBJECT,
            404: RequisitionErrorSerializer,
        },
    )
    @transaction.atomic
    def post(self, request, pk):
        requisition = self.get_object(pk)
        requisition = get_object_or_404(Requisition.objects.select_for_update(), pk=requisition.pk)

        if requisition.status != Requisition.Status.APPROVED:
            return Response(
                {"detail": "Only approved requisitions can be received."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        before = snapshot(requisition)
        receive_requisition(requisition)
        requisition.refresh_from_db()
        record_audit(
            action=AuditLog.Action.OTHER,
            module=MODULE,
            request=request,
            instance=requisition,
            details="Requisition received; awaiting delivery.",
            changes=diff(before, snapshot(requisition)),
        )

        return Response(
            RequisitionSerializer(requisition, context={"request": request}).data, status=status.HTTP_200_OK
        )


class SpecificationDelegateView(RequisitionAccessMixin, APIView):
    @extend_schema(
        tags=["REQUISITIONS"],
        summary="Delegate the technical specifications of a requisition",
        description=(
            "Assigns a draft requisition to a knowledgeable user so the "
            "technical specifications can be completed. The request cannot be "
            "submitted while a delegation is pending."
        ),
        operation_id="requisition_delegate",
        request=SpecificationDelegationSerializer,
        responses={
            201: SpecificationDelegationSerializer,
            400: OpenApiTypes.OBJECT,
            404: RequisitionErrorSerializer,
        },
    )
    def post(self, request, pk):
        requisition = self.get_object(pk)
        delegator = current_user(request)
        if delegator is None:
            return Response(
                {"detail": "No active user exists to act as the delegator."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if requisition.status != Requisition.Status.DRAFT:
            return Response(
                {
                    "detail": (
                        "Technical specifications can only be delegated on "
                        "draft requisitions."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if pending_specification_delegation(requisition) is not None:
            return Response(
                {
                    "detail": (
                        "This request already has a pending technical "
                        "specification delegation."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = SpecificationDelegationSerializer(
            data=request.data,
            context={"request": request, "delegated_by": delegator},
        )
        serializer.is_valid(raise_exception=True)
        delegation = serializer.save(
            requisition=requisition, delegated_by=delegator
        )

        record_audit(
            action=AuditLog.Action.CREATE,
            module=MODULE,
            request=request,
            instance=delegation,
            details=(
                f"Technical specifications delegated to "
                f"{delegation.delegated_to}."
            ),
        )
        notify_delegate_assignment(delegation)

        return Response(serializer.data, status=status.HTTP_201_CREATED)


class SpecificationDelegationListView(RequisitionAccessMixin, APIView):
    @extend_schema(
        tags=["REQUISITIONS"],
        summary="List requisitions delegated to the logged-in user",
        description=(
            "Returns the technical specification delegations assigned to the "
            "authenticated user, most recent first."
        ),
        operation_id="specification_delegation_list",
        request=None,
        parameters=[
            OpenApiParameter(
                "status", str, description="Filter by PENDING or RETURNED."
            ),
            OpenApiParameter("page", int, description="Page number."),
            OpenApiParameter(
                "page_size", int, description="Number of results per page."
            ),
        ],
        responses={200: SpecificationDelegationPageSerializer, 400: OpenApiTypes.OBJECT},
    )
    def get(self, request):
        user = current_user(request)
        delegations = SpecificationDelegation.objects.select_related(
            "requisition", "delegated_by", "delegated_to"
        )
        if user is None:
            delegations = delegations.none()
        else:
            delegations = delegations.filter(delegated_to=user)

        delegation_status = request.query_params.get("status", "").strip()
        if delegation_status:
            delegations = delegations.filter(status=delegation_status.upper())

        paginator = PageNumberPagination()
        paginator.page_size_query_param = "page_size"
        page = paginator.paginate_queryset(delegations, request, view=self)
        return paginator.get_paginated_response(
            SpecificationDelegationSerializer(page, many=True).data
        )


class TechnicalSpecificationView(RequisitionAccessMixin, APIView):
    @extend_schema(
        tags=["REQUISITIONS"],
        summary="Save the technical specifications and return the request",
        description=(
            "Saves the technical specifications on the requisition and marks "
            "the pending delegation as returned, handing control back to the "
            "requester. Only the assigned delegate may call this endpoint."
        ),
        operation_id="requisition_specifications",
        request=TechnicalSpecificationSerializer,
        responses={
            200: RequisitionSerializer,
            400: OpenApiTypes.OBJECT,
            403: RequisitionErrorSerializer,
            404: RequisitionErrorSerializer,
        },
    )
    def post(self, request, pk):
        # Fetched without the owner scoping: the delegate is usually not the
        # requester, so access is granted through the pending delegation below.
        requisition = get_object_or_404(Requisition.objects.all(), pk=pk)

        user = current_user(request)
        delegation = (
            requisition.specification_delegations.filter(
                status=SpecificationDelegation.Status.PENDING,
                delegated_to=user,
            ).first()
            if user is not None
            else None
        )
        if delegation is None:
            return Response(
                {
                    "detail": (
                        "Only the assigned delegate can save the technical "
                        "specifications."
                    )
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        serializer = TechnicalSpecificationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        before = snapshot(requisition)
        with transaction.atomic():
            requisition.technical_specifications = serializer.validated_data[
                "technical_specifications"
            ]
            requisition.save(
                update_fields=["technical_specifications", "updated_at"]
            )
            delegation.status = SpecificationDelegation.Status.RETURNED
            delegation.save(update_fields=["status", "updated_at"])

        record_audit(
            action=AuditLog.Action.UPDATE,
            module=MODULE,
            request=request,
            instance=requisition,
            details="Technical specifications saved by the delegate.",
            changes=diff(before, snapshot(requisition)),
        )
        record_audit(
            action=AuditLog.Action.RETURN,
            module=MODULE,
            request=request,
            instance=delegation,
            details="Request returned to the requester after the technical "
            "specifications were completed.",
        )
        notify_requester_specifications_returned(delegation)

        requisition.refresh_from_db()
        return Response(
            RequisitionSerializer(requisition, context={"request": request}).data, status=status.HTTP_200_OK
        )


# My requisitions (DH-002 / DH-003): a Department Head's own requests

class MyRequisitionListCreateView(MyRequisitionAccessMixin, APIView):
    @extend_schema(
        tags=["REQUISITIONS"],
        summary="List my requisitions",
        description=(
            "Returns the authenticated user's own requisitions with their "
            "statuses, most recent first."
        ),
        operation_id="my_requisition_list",
        request=None,
        parameters=[
            OpenApiParameter("search", str, description="Search the title."),
            OpenApiParameter(
                "status", str, description="Filter by DRAFT or SUBMITTED."
            ),
            OpenApiParameter(
                "request_type",
                str,
                description="Filter by goods or services.",
            ),
            OpenApiParameter(
                "is_emergency",
                bool,
                description="Filter by the emergency flag (true or false).",
            ),
            OpenApiParameter("page", int, description="Page number."),
            OpenApiParameter(
                "page_size", int, description="Number of results per page."
            ),
        ],
        responses={200: RequisitionPageSerializer, 400: OpenApiTypes.OBJECT},
    )
    def get(self, request):
        return _list_requisitions(self, request)

    @extend_schema(
        tags=["REQUISITIONS"],
        summary="Save a requisition draft",
        description=(
            "Requires an active, signed-in user with an active department assignment. "
            "A selected department must be assigned to the requester. Saves a draft. Partial "
            "data is allowed: only the title is required to save a draft, "
            "and the department, the request type, the items and their "
            "estimated costs can be completed before it is submitted."
        ),
        operation_id="my_requisition_create_draft",
        request=RequisitionSerializer,
        responses={201: RequisitionSerializer, 400: OpenApiTypes.OBJECT, 403: OpenApiTypes.OBJECT},
    )
    def post(self, request):
        return _create_requisition(self, request)


class MyRequisitionDetailView(MyRequisitionAccessMixin, APIView):
    @extend_schema(
        tags=["REQUISITIONS"],
        summary="Retrieve one of my requisitions",
        operation_id="my_requisition_retrieve",
        request=None,
        responses={200: RequisitionSerializer, 404: RequisitionErrorSerializer},
    )
    def get(self, request, pk):
        return _retrieve_requisition(self, request, pk)

    @extend_schema(
        tags=["REQUISITIONS"],
        summary="Update a requisition draft",
        description=(
            "Updates a draft requisition with partial data. Submitted "
            "requisitions are locked and can no longer be changed."
        ),
        operation_id="my_requisition_partial_update",
        request=RequisitionSerializer,
        responses={
            200: RequisitionSerializer,
            400: OpenApiTypes.OBJECT,
            404: RequisitionErrorSerializer,
        },
    )
    def patch(self, request, pk):
        return _update_requisition(self, request, pk)


class MyRequisitionSubmitView(MyRequisitionAccessMixin, APIView):
    @extend_schema(
        tags=["REQUISITIONS"],
        summary="Submit a requisition draft",
        description=(
            "Submits a draft requisition for approval. The draft must be "
            "complete: a department, a request type and at least one item "
            "with an estimated cost are required, and an emergency request "
            "needs its justification. Submitted requisitions are locked and "
            "the requester is notified."
        ),
        operation_id="my_requisition_submit",
        request=None,
        responses={
            200: RequisitionSerializer,
            400: OpenApiTypes.OBJECT,
            404: RequisitionErrorSerializer,
        },
    )
    def post(self, request, pk):
        return _submit_requisition(self, request, pk)


# Supporting documents (DH-002): the requester attaches files to their own request

class MyRequisitionAttachmentListCreateView(MyRequisitionAccessMixin, APIView):
    parser_classes = [MultiPartParser, FormParser]

    @extend_schema(
        tags=["REQUISITIONS"],
        summary="List supporting documents of my purchase request",
        operation_id="my_requisition_attachment_list",
        request=None,
        responses={
            200: RequisitionAttachmentSerializer(many=True),
            404: RequisitionErrorSerializer,
        },
    )
    def get(self, request, pk):
        requisition = self.get_object(pk)
        return Response(
            RequisitionAttachmentSerializer(
                requisition.attachments.all(),
                many=True,
                context={"request": request},
            ).data
        )

    @extend_schema(
        tags=["REQUISITIONS"],
        summary="Attach a supporting document to a purchase request",
        description=(
            "Uploads a supporting document (PDF, image, Word or Excel, up to "
            "5 MB). Only draft or returned purchase requests accept uploads."
        ),
        operation_id="my_requisition_attachment_create",
        request={"multipart/form-data": RequisitionAttachmentUploadSerializer},
        responses={
            201: RequisitionAttachmentUploadSerializer,
            400: OpenApiTypes.OBJECT,
            404: RequisitionErrorSerializer,
        },
    )
    def post(self, request, pk):
        requisition = self.get_object(pk)
        if not is_editable(requisition):
            return Response(
                {
                    "detail": (
                        "Documents can only be added to draft or returned "
                        "requisitions."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        serializer = RequisitionAttachmentUploadSerializer(
            data=request.data, context={"request": request}
        )
        serializer.is_valid(raise_exception=True)
        attachment = serializer.save(
            requisition=requisition,
            uploaded_by=current_user(request),
            original_name=serializer.validated_data["file"].name,
        )
        record_audit(
            action=AuditLog.Action.CREATE,
            module=MODULE,
            request=request,
            instance=attachment,
            details=f"Supporting document '{attachment.original_name}' added.",
        )
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class RequisitionAttachmentFileView(RequisitionAccessMixin, APIView):
    """Stream a private supporting document for a visible requisition."""

    # A requester's own request; Store Managers see only their own (P3).
    permission_classes = [IsRequester, StoreManagerOwnRequisitionOnly]

    @extend_schema(
        tags=["REQUISITIONS"],
        summary="Open a supporting document of a purchase request",
        operation_id="requisition_attachment_file",
        request=None,
        responses={
            (200, "application/octet-stream"): OpenApiTypes.BINARY,
            404: RequisitionErrorSerializer,
        },
    )
    def get(self, request, pk, attachment_id):
        requisition = self.get_object(pk)
        attachment = get_object_or_404(requisition.attachments, pk=attachment_id)
        try:
            handle = attachment.file.open("rb")
        except FileNotFoundError as exc:
            raise NotFound("The stored document could not be found.") from exc

        content_type = (
            _OFFICE_DOCUMENT_TYPES.get(attachment.original_name.rsplit(".", 1)[-1].lower())
            or mimetypes.guess_type(attachment.original_name)[0]
            or "application/octet-stream"
        )
        response = FileResponse(
            handle,
            as_attachment=content_type
            not in {"application/pdf", "image/png", "image/jpeg"},
            filename=attachment.original_name,
            content_type=content_type,
        )
        response["Cache-Control"] = "private, no-store"
        response["X-Content-Type-Options"] = "nosniff"
        response["Content-Security-Policy"] = "sandbox"
        return response


class MyRequisitionAttachmentDetailView(MyRequisitionAccessMixin, APIView):
    @extend_schema(
        tags=["REQUISITIONS"],
        summary="Remove a supporting document from my purchase request",
        operation_id="my_requisition_attachment_delete",
        request=None,
        responses={
            204: None,
            400: OpenApiTypes.OBJECT,
            404: RequisitionErrorSerializer,
        },
    )
    def delete(self, request, pk, attachment_id):
        requisition = self.get_object(pk)
        if not is_editable(requisition):
            return Response(
                {
                    "detail": (
                        "Documents can only be removed from draft or returned "
                        "requisitions."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        attachment = get_object_or_404(requisition.attachments, pk=attachment_id)
        attachment.file.delete(save=False)
        audited_delete(attachment, request, MODULE)
        return Response(status=status.HTTP_204_NO_CONTENT)


# Request review (DH-004): a Department Head reviews their department's requests

def finance_audit_request_ids():
    """Finance returns and older parallel rejections are identified by audit."""
    ids = AuditLog.objects.filter(
        module=MODULE, object_type='requisitions.Requisition',
    ).filter(
        Q(action=AuditLog.Action.RETURN, details__startswith='Requisition returned for revision by Finance.')
        | Q(action=AuditLog.Action.REJECT, details__startswith='Requisition rejected at Finance level'),
    ).values_list('object_id', flat=True)
    return [int(value) for value in ids if str(value).isdigit()]


def finance_notified_request_ids():
    from notifications.models import Notification, NotificationEvent
    ids = Notification.objects.filter(related_type='requisitions.Requisition',
        event=NotificationEvent.APPROVAL_REQUEST, approval_level__role__iregex=FINANCE_ROLE_PATTERN,
    ).values_list('related_id', flat=True)
    return [int(value) for value in ids if str(value).isdigit()]


def has_finance_history(requisition):
    from notifications.models import Notification, NotificationEvent
    return (requisition.reviews.filter(level__role__iregex=FINANCE_ROLE_PATTERN).exists()
            or Notification.objects.filter(related_type='requisitions.Requisition', related_id=str(requisition.pk),
                event=NotificationEvent.APPROVAL_REQUEST, approval_level__role__iregex=FINANCE_ROLE_PATTERN).exists()
            or AuditLog.objects.filter(module=MODULE, object_type='requisitions.Requisition',
                object_id=str(requisition.pk)).filter(
                    Q(action=AuditLog.Action.RETURN, details__startswith='Requisition returned for revision by Finance.')
                    | Q(action=AuditLog.Action.REJECT, details__startswith='Requisition rejected at Finance level'),
                ).exists())


def _can_review(user, requisition):
    """Review access includes the current stage's assigned delegate."""
    if approval_level_for_user(user, requisition) is not None:
        return True
    if user is None or requisition.department_id is None:
        return False
    if acts_as_admin(user):
        return True
    if is_department_head(user, requisition):
        return True
    if requisition.reviews.filter(reviewer=user).exists():
        from departments.reviewers import reviewer_assignments_for_request
        from shared_auth.grants import reviewed_shop_ids
        if (requisition.shop_id and requisition.shop_id in reviewed_shop_ids(user)) or (
            not requisition.shop_id and reviewer_assignments_for_request(requisition).filter(user=user).exists()
        ):
            return True
    if is_finance_user(user) and user.pk != requisition.requester_id:
        if has_finance_history(requisition):
            return True
        if requisition.exception_authorized_by_id == user.pk or current_round_reviews(requisition).filter(
            reviewer=user, level__role__iregex=FINANCE_ROLE_PATTERN,
        ).exists():
            return True
    return bool(
        is_budget_holder(user)
        and requests_in_holder_scope(Requisition.objects.filter(pk=requisition.pk), user).exists()
        and (
            any(is_budget_holder_level(level) for level in current_approval_levels(requisition))
            or requisition.budget_reserved_amount is not None
            or requisition.reviews.filter(level__role__iregex=BUDGET_HOLDER_ROLE_PATTERN).exists()
        )
    )


class RequisitionReviewHistoryView(APIView):
    """Older department-workflow requests the signed-in user has reviewed.

    Catalogue decisions are listed by the catalogue decision history instead.
    """

    @extend_schema(
        tags=["REQUISITIONS"],
        summary="List requests the current user has reviewed",
        operation_id="requisition_review_history",
        request=None,
        parameters=[
            OpenApiParameter("page", int, description="Page number."),
            OpenApiParameter("page_size", int, description="Number of results per page."),
        ],
        responses={200: RequisitionPageSerializer},
    )
    def get(self, request):
        user = current_user(request)
        requisitions = Requisition.objects.filter(reviews__reviewer=user).exclude(
            routing_mode="catalogue").exclude(requester=user).distinct().order_by("-updated_at", "-pk")
        paginator = PageNumberPagination()
        paginator.page_size_query_param = "page_size"
        page = paginator.paginate_queryset(requisitions, request, view=self)
        return paginator.get_paginated_response(
            RequisitionSerializer(page, many=True, context={"request": request}).data
        )


class RequisitionReviewListView(RequisitionAccessMixin, APIView):
    serializer_class = RequisitionSerializer

    def get_review_serializer_class(self):
        return self.serializer_class

    @extend_schema(
        tags=["REQUISITIONS"],
        summary="List purchase requests available for review",
        description=(
            "Department Heads see submitted requests in their departments. Budget Holders "
            "see current budget-stage requests and previous budget decisions in "
            "departments where they own an active cost centre. Own requests are "
            "excluded. can_review identifies requests at the viewer's current stage."
        ),
        operation_id="requisition_review_list",
        request=None,
        parameters=[
            OpenApiParameter("search", str, description="Search the title."),
            OpenApiParameter("page", int, description="Page number."),
            OpenApiParameter(
                "page_size", int, description="Number of results per page."
            ),
        ],
        responses={200: RequisitionPageSerializer, 400: OpenApiTypes.OBJECT},
    )
    @cached_read
    def get(self, request):
        user = current_user(request)
        requisitions = self.get_review_queryset(user)
        search = request.query_params.get("search", "").strip()
        if search:
            requisitions = requisitions.filter(title__icontains=search)

        paginator = PageNumberPagination()
        paginator.page_size_query_param = "page_size"
        page = paginator.paginate_queryset(requisitions, request, view=self)
        return paginator.get_paginated_response(
            self.get_review_serializer_class()(page, many=True, context={"request": request}).data
        )

    def get_review_queryset(self, user):
        """Role-specific queue scope; search and pagination remain shared."""
        requisitions = self.get_queryset().filter(department__isnull=False)
        if is_budget_holder(user) and not acts_as_admin(user):
            # Include their department's budget decisions for the existing history tabs.
            requisitions = requests_in_holder_scope(requisitions, user).filter(
                Q(status=Requisition.Status.SUBMITTED, current_level__role__iregex=BUDGET_HOLDER_ROLE_PATTERN)
                | Q(status=Requisition.Status.SUBMITTED, current_level__route_stages__is_parallel=True,
                    current_level__route_stages__route_id=F("workflow_route_id"),
                    workflow_route__stages__is_parallel=True,
                    workflow_route__stages__approval_level__role__iregex=BUDGET_HOLDER_ROLE_PATTERN)
                | Q(budget_reserved_amount__isnull=False)
                | Q(reviews__level__role__iregex=BUDGET_HOLDER_ROLE_PATTERN)
            ).exclude(requester=user).distinct()
        elif is_finance_user(user) and not acts_as_admin(user):
            requisitions = self.get_finance_review_queryset(user)
        else:
            requisitions = requisitions.filter(status=Requisition.Status.SUBMITTED)
            if user is None:
                requisitions = requisitions.none()
            elif not acts_as_admin(user):
                # Keep the established Department Head review workspace.
                requisitions = requisitions.filter(department__head=user, shop__isnull=True).exclude(requester=user)
        if user and user.is_active and not acts_as_admin(user):
            # A user can hold another role as well as being an assigned department head.
            # Keep that role's queue and include submitted requests they head.
            headed = self.get_queryset().filter(status=Requisition.Status.SUBMITTED,
                department__head=user, department__is_active=True, shop__isnull=True,
                department__activation_pending=False).exclude(requester=user)
            requisitions = self.get_queryset().filter(
                Q(pk__in=requisitions.values('pk')) | Q(pk__in=headed.values('pk'))
            )
        from shared_auth.grants import reviewed_shop_ids
        from departments.reviewers import reviewer_scopes
        if user and (reviewer_scopes(user).exists() or reviewed_shop_ids(user)):
            assigned = assigned_reviewer_queue(self.get_queryset(), user)
            requisitions = self.get_queryset().filter(
                Q(pk__in=requisitions.values("pk")) | Q(pk__in=assigned.values("pk"))
            )
        from approvals.models import Delegation
        from configuration.services import organisation_today

        today = organisation_today()
        from configuration.models import EscalationRule
        if user and (Delegation.objects.filter(delegate=user, is_active=True, start_date__lte=today, end_date__gte=today).exists()
                or EscalationRule.objects.filter(is_active=True, transfer_approval=True).exists()):
            candidates = self.get_queryset().filter(status=Requisition.Status.SUBMITTED, department__isnull=False)
            delegated_ids = [item.pk for item in candidates if approval_level_for_user(user, item)]
            requisitions = self.get_queryset().filter(Q(pk__in=requisitions.values('pk')) | Q(pk__in=delegated_ids))
        return requisitions


    def get_finance_review_queryset(self, user):
        stages = WorkflowRouteStage.objects.filter(route_id=OuterRef("workflow_route_id"))
        reviews = RequisitionReview.objects.filter(
            requisition_id=OuterRef("pk"), created_at__gte=OuterRef("submitted_at"),
        )
        candidates = self.get_queryset().prefetch_related(None).filter(
            status=Requisition.Status.SUBMITTED, department__isnull=False,
        ).exclude(requester=user).alias(
            at_parallel_step=Exists(stages.filter(is_parallel=True, approval_level_id=OuterRef("current_level_id"))),
            parallel_finance=Exists(stages.filter(is_parallel=True, approval_level__role__iregex=FINANCE_ROLE_PATTERN)),
            current_decided=Exists(reviews.filter(level_id=OuterRef("current_level_id"))),
            parallel_finance_decided=Exists(reviews.filter(
                level__role__iregex=FINANCE_ROLE_PATTERN,
                level__route_stages__route_id=OuterRef("workflow_route_id"),
                level__route_stages__is_parallel=True,
            )),
            signed_budget=Exists(reviews.filter(reviewer=user, level__role__iregex=BUDGET_HOLDER_ROLE_PATTERN)),
        ).filter(
            Q(current_level__role__iregex=FINANCE_ROLE_PATTERN, at_parallel_step=False, current_decided=False)
            | Q(at_parallel_step=True, parallel_finance=True, parallel_finance_decided=False),
        ).exclude(at_parallel_step=True, signed_budget=True)
        eligible = [item.pk for item in candidates if approval_level_for_user(user, item) is not None]
        return self.get_queryset().filter(pk__in=eligible)


class RequisitionReviewDetailView(RequisitionAccessMixin, APIView):
    serializer_class = RequisitionReviewDetailSerializer

    @extend_schema(
        tags=["REQUISITIONS"],
        summary="View the details of a purchase request for review",
        description=(
            "Returns the request information, items with estimated costs, "
            "supporting documents, budget impact and current status. Department Heads "
            "and assigned Budget Holders may review their scoped requests. "
            "available_actions lists the decisions the viewer may take now. "
            "approval_blocked_reason is null when approve is available; otherwise it "
            "explains in plain English why the viewer cannot approve: segregation of "
            "duties (they submitted the request or acted at another stage), a total "
            "above their approval limit, the request not being at their stage, or an "
            "outstanding budget, cost or Finance check. The approve endpoint returns "
            "the same reasons."
        ),
        operation_id="requisition_review_retrieve",
        request=None,
        responses={
            200: RequisitionReviewDetailSerializer,
            403: RequisitionErrorSerializer,
            404: RequisitionErrorSerializer,
        },
    )
    def get(self, request, pk):
        requisition = self.get_object(pk)
        if not _can_review(current_user(request), requisition):
            return Response(
                {
                    "detail": (
                        "Only an assigned reviewer, a routed Finance reviewer or an assigned Budget Holder "
                        "can review this request."
                    )
                },
                status=status.HTTP_403_FORBIDDEN,
            )
        user = current_user(request)
        # Older requests may have been submitted before their item budgets were
        # approved. Fill only missing prices, using the original submission date,
        # before computing review totals and approval availability.
        from .budget_ledger import apply_budget_prices
        apply_budget_prices(requisition, request=request)
        deciding_level, blocked_reason = approval_access(user, requisition)
        try:
            total = approval_request_total(requisition)
        except ValidationError:
            total = None
        blocked_reason = blocked_reason or approval_limit_reason(deciding_level, total)
        can_approve = blocked_reason is None
        is_finance_stage = is_finance_level(deciding_level)
        can_validate_budget = bool(is_finance_stage and not finance_budget_validated(requisition))
        scoped_holder = None
        if is_budget_holder(user) and (
            is_budget_holder_level(deciding_level)
            or not (acts_as_admin(user) or is_finance_user(user)
                    or is_department_head(user, requisition)
                    or (requisition.shop_id and is_department_head_level(deciding_level)))
        ):
            scoped_holder = user
        budget = request_budget(
            requisition, holder=scoped_holder,
            approval_level=deciding_level if is_budget_holder_level(deciding_level) else None,
        )
        if is_finance_stage:
            can_approve = can_approve and finance_budget_validated(requisition)
        elif can_approve and is_budget_holder_level(deciding_level):
            can_approve = bool(
                budget and budget["has_budget"] and budget["financial_year"]
                and not budget["financial_year"]["is_closed"]
                and not budget["exceeds_available"]
                and not budget["item_budget_issue"]
                and total is not None
            )
        can_approve = can_approve and not requisition.budget_exception_requested_at
        if not can_approve and blocked_reason is None:
            # The caller holds this stage; a budget, cost or Finance check is outstanding.
            if requisition.budget_exception_requested_at:
                blocked_reason = "A budget exception was requested, so Finance must review this request first."
            elif is_finance_stage:
                blocked_reason = "Validate the budget before approving this requisition."
            elif total is None:
                blocked_reason = "Every item needs a positive quantity and estimated cost before approval."
            elif budget and budget["item_budget_issue"]:
                blocked_reason = budget["item_budget_issue"]
            else:
                blocked_reason = "The available budget does not cover this request."
        data = self.serializer_class(
            requisition,
            context={
                "request": request,
                "request_budget": budget,
                "budget_holder": scoped_holder,
                "can_approve": can_approve,
                "approval_blocked_reason": blocked_reason,
                "can_validate_budget": can_validate_budget,
                "can_reject": requisition.status == Requisition.Status.SUBMITTED and _can_decide(user, requisition),
                "can_return": _can_return(user, requisition),
            },
        ).data
        record_audit(
            action=AuditLog.Action.VIEW, module=MODULE, request=request,
            instance=requisition, details="Procurement request opened for approval review.",
        )
        return Response(
            data,
            status=status.HTTP_200_OK,
        )


@extend_schema_view(get=extend_schema(
    tags=["FINANCE"], operation_id="finance_review_list",
    parameters=[OpenApiParameter('history', str, description='Set to 1 to include requests previously reviewed or returned by Finance.')],
    responses={
        200: {
            "allOf": [
                {"$ref": "#/components/schemas/RequisitionPage"},
                {
                    "type": "object",
                    "properties": {"results": {"type": "array", "items": finance_review_schema("Requisition")}},
                },
            ],
        },
        400: OpenApiTypes.OBJECT,
    },
    summary="List requests pending Finance approval",
    description=(
        "Paginated Finance work queue, with title search. Includes the pending Finance "
        "branch of parallel Finance/Budget Holder steps and sequential Finance stages. "
        "Own requests and completed Finance decisions are excluded by default; history=1 includes Finance history. Active Finance "
        "users or administrators are required, including in open-access mode. "
        "Approve with POST /api/requisitions/{id}/approve/. Return or reject with "
        "POST /api/finance/review/{id}/return/ or POST /api/finance/review/{id}/reject/."
    ),
))
class FinanceReviewListView(RequisitionReviewListView):
    """The existing review queue scoped to the caller's pending Finance branch."""

    permission_classes = [CanAccessFinance, AuditorReadOnly]

    serializer_class = FinanceReviewSerializer

    def get_review_serializer_class(self):
        if self.request.query_params.get('summary') == 'budget':
            return FinanceBudgetQueueSerializer
        return self.serializer_class

    def get_review_queryset(self, user):
        queryset = self.get_finance_review_queryset(user)
        if self.request.query_params.get('history') == '1':
            reviewed = RequisitionReview.objects.filter(level__role__iregex=FINANCE_ROLE_PATTERN).values('requisition_id')
            ids = finance_audit_request_ids() + finance_notified_request_ids()
            visible = Requisition.objects.filter(archived_at__isnull=True).exclude(requester=user)
            queryset = visible.filter(Q(pk__in=queryset.values('pk')) | Q(pk__in=reviewed) | Q(pk__in=ids)).select_related(
                'requester', 'department', 'school', 'current_level', 'workflow_route',
                'single_source_purchase__supplier',
            ).prefetch_related('sourcing_document_links__solicitation', 'solicitations', 'items__catalogue_item', 'payments', 'attachments')
        if self.request.query_params.get('summary') == 'budget':
            return queryset.prefetch_related(None)
        return queryset.prefetch_related(Prefetch(
            "finance_escalations",
            queryset=FinanceEscalation.objects.select_related("escalated_by").order_by("-submission_at")[:1],
            to_attr="review_escalations",
        ))


@extend_schema_view(get=extend_schema(
    tags=["FINANCE"], operation_id="finance_review_retrieve",
    responses={
        200: finance_review_schema("RequisitionReviewDetail"),
        403: RequisitionErrorSerializer,
        404: RequisitionErrorSerializer,
    },
    summary="Review a request routed to Finance",
    description=(
        "Returns requester, department, estimated costs, supporting documents, budget "
        "impact and independent stage decisions. Parallel stage states remain separate. "
        "Successful review access is audited. Drafts and returned requests remain private."
    ),
))
class FinanceReviewDetailView(RequisitionReviewDetailView):
    permission_classes = [CanAccessFinance, AuditorReadOnly]
    serializer_class = FinanceReviewDetailSerializer

    def get_object(self, pk):
        user = current_user(self.request)
        candidate = Requisition.objects.filter(pk=pk, status=Requisition.Status.RETURNED_FOR_REVISION,
            archived_at__isnull=True).exclude(requester=user).first()
        if candidate and is_finance_user(user) and has_finance_history(candidate):
            return candidate
        return super().get_object(pk)


# Department budget (DH-008): a Department Head views their department's budget

class DepartmentBudgetView(APIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAuthenticated, IsInternalUser, IsNotStoreManager, IsNotAuditor]

    @extend_schema(
        tags=["BUDGETS"],
        summary="View my department's budget",
        description=(
            "Returns the department's allocated budget for a financial year "
            "(set by an administrator), what is pending, committed and spent "
            "by its purchase requests, the available balance and the "
            "utilization. A Department Head sees their own department; Budget Holders "
            "see departments with an active cost centre assigned to them. Holders "
            "with multiple departments and administrators must select department. "
            "Budget-approved requests at later stages already count as committed. Without "
            "the financial_year parameter the current year is used."
        ),
        operation_id="department_budget",
        request=None,
        parameters=[
            OpenApiParameter(
                "financial_year", int, description="Financial year id."
            ),
            OpenApiParameter(
                "department",
                int,
                description="Department id (administrators or assigned Budget Holders).",
            ),
        ],
        responses={
            200: DepartmentBudgetSerializer,
            400: OpenApiTypes.OBJECT,
            403: RequisitionErrorSerializer,
            404: RequisitionErrorSerializer,
        },
    )
    def get(self, request):
        user = current_user(request)
        if user is None:
            return Response(
                {"detail": "Only a Department Head can view a department budget."},
                status=status.HTTP_403_FORBIDDEN,
            )

        reviewer_scope = None
        department_id = request.query_params.get("department", "").strip()
        is_admin = acts_as_admin(user)
        headed_department = None if is_admin else Department.objects.filter(head=user).first()
        holder = None
        if is_admin:
            if not department_id:
                return Response(
                    {"detail": "The department parameter is required."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if not department_id.isdigit():
                return Response(
                    {"detail": "The department parameter must be a number."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            department = get_object_or_404(Department, pk=int(department_id))
        elif headed_department is not None and not department_id:
            department = headed_department
        elif is_budget_holder(user):
            holder = user
            departments = budget_holder_departments(user)
            if department_id:
                if not department_id.isdigit():
                    raise ValidationError({"department": "The department parameter must be a number."})
                department = departments.filter(pk=int(department_id)).first()
                if department is None:
                    raise PermissionDenied("You may only view budgets assigned to you through an active cost centre.")
            else:
                choices = list(departments[:2])
                if not choices:
                    raise PermissionDenied("No active department budget is assigned to you.")
                if len(choices) > 1:
                    raise ValidationError({"department": "Select a department when you hold more than one budget."})
                department = choices[0]
        else:
            # A Department Head only ever sees their own department.
            department = headed_department
            if department is None:
                from configuration.reviewer_budget_scope import reviewer_budget_scope

                from departments.reviewers import reviewer_scopes
                scopes = list(reviewer_scopes(user))
                if not scopes:
                    raise PermissionDenied("No reviewer scope is assigned to you.")
                reviewer_scope = reviewer_budget_scope(scopes)

        year_id = request.query_params.get("financial_year", "").strip()
        if year_id:
            if not year_id.isdigit():
                return Response(
                    {"detail": "The financial_year parameter must be a number."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            year = FinancialYear.objects.filter(pk=int(year_id)).first()
            if year is None:
                return Response(
                    {"detail": "Financial year not found."},
                    status=status.HTTP_404_NOT_FOUND,
                )
        else:
            year = default_financial_year()

        if reviewer_scope is not None:
            from configuration.models import BudgetItem
            from .budget import item_scope_budget

            plans = list(BudgetItem.objects.filter(reviewer_scope, line__allocation__financial_year=year)
                         .select_related("section", "line__allocation__cost_center__department"))
            summary = item_scope_budget(None, year, plans)
            summary["available_years"] = available_financial_years()
            return Response(DepartmentBudgetSerializer(summary).data)

        school = None
        if not is_admin and holder is None:
            membership = DepartmentMembership.objects.filter(
                user=user, department=department, is_active=True, is_primary=True,
            ).select_related('school').first()
            if membership:
                school = membership.school
        if holder is not None:
            summary = holder_department_budget(department, year, holder)
        else:
            summary = department_budget(department, year, school=school)
        summary["available_years"] = available_financial_years()
        return Response(
            DepartmentBudgetSerializer(summary).data, status=status.HTTP_200_OK
        )

class FinanceDocumentVerificationListView(generics.GenericAPIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [CanAccessFinance, AuditorReadOnly]
    serializer_class = FinanceDocumentVerificationSerializer

    @extend_schema(
        tags=["FINANCE"],
        summary="List requisition documents for Finance verification",
        description=(
            "Lists attachments for requests at a Finance approval step, approved by Finance in the "
            "current round, or in a post-approval state. Filter by document verification status."
        ),
        operation_id="finance_document_verification_list",
        responses={200: FinanceDocumentVerificationSerializer(many=True)},
    )
    def get(self, request):
        from .finance_documents import finance_document_requisitions

        attached = RequisitionAttachment.objects.order_by().values("requisition_id")
        eligible = finance_document_requisitions(Requisition.objects.filter(pk__in=attached))
        queryset = RequisitionAttachment.objects.filter(requisition__in=eligible).select_related(
            "requisition",
            "uploaded_by",
            "reviewed_by",
        ).order_by("uploaded_at", "id")

        verification_status = request.query_params.get("status")

        if verification_status:
            valid_statuses = [
                choice[0]
                for choice in RequisitionAttachment.VerificationStatus.choices
            ]
            if verification_status not in valid_statuses:
                return Response(
                    {"detail": "Invalid verification status."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            queryset = queryset.filter(
                verification_status=verification_status
            )

        serializer = FinanceDocumentVerificationSerializer(
            queryset,
            many=True,
            context={"request": request},
        )
        return Response(serializer.data)
    
class FinanceDocumentVerificationDecisionView(generics.GenericAPIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [CanAccessFinance, AuditorReadOnly]
    serializer_class = FinanceDocumentVerificationSerializer

    @extend_schema(
        tags=["FINANCE"],
        summary="Verify or reject a requisition document",
        description=(
            "Applies the Finance document list's requisition scope. "
            "Requesters cannot decide on their own requisition's documents."
        ),
        operation_id="finance_document_verification_decision",
        request=FinanceDocumentDecisionSerializer,
        responses={
            200: FinanceDocumentVerificationSerializer,
            400: OpenApiTypes.OBJECT,
            403: RequisitionErrorSerializer,
            404: RequisitionErrorSerializer,
        },
    )
    def post(self, request, pk):
        from .finance_documents import finance_document_requisitions

        with transaction.atomic():
            reference = get_object_or_404(
                RequisitionAttachment.objects.only("requisition_id"), pk=pk,
            )
            requisition = get_object_or_404(
                Requisition.objects.select_for_update(), pk=reference.requisition_id,
            )
            if not finance_document_requisitions(Requisition.objects.filter(pk=requisition.pk)).exists():
                raise NotFound("This document is outside the Finance verification scope.")
            if requisition.requester_id == request.user.pk:
                raise PermissionDenied("You cannot verify or reject documents on your own requisition.")
            attachment = get_object_or_404(
                RequisitionAttachment.objects.select_for_update(), pk=pk, requisition=requisition,
            )
            serializer = FinanceDocumentDecisionSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            decision = serializer.validated_data["decision"]
            comment = serializer.validated_data.get("comment", "").strip()

            if (
                attachment.verification_status
                != RequisitionAttachment.VerificationStatus.PENDING
            ):
                return Response(
                    {
                        "detail": (
                            "This document has already been reviewed."
                        )
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            attachment.verification_status = decision
            attachment.reviewed_by = request.user
            attachment.reviewed_at = timezone.now()
            attachment.verification_comment = comment
            attachment.save(
                update_fields=[
                    "verification_status",
                    "reviewed_by",
                    "reviewed_at",
                    "verification_comment",
                ]
            )

            record_audit(
                action=AuditLog.Action.UPDATE,
                module="finance",
                request=request,
                instance=attachment,
                details=(
                    f"Document '{attachment.original_name}' "
                    f"{decision} by Finance. {comment}"
                ),
            )

        return Response(
            FinanceDocumentVerificationSerializer(
                attachment,
                context={"request": request},
            ).data,
            status=status.HTTP_200_OK,
        )
    
    
class FinancePaymentAccessMixin:
    authentication_classes = [SessionAuthentication]
    permission_classes = [CanAccessFinance, AuditorReadOnly]

    def get_queryset(self):
        return RequisitionPayment.objects.select_related("requisition", "confirmed_by")


class PaymentConfirmView(FinancePaymentAccessMixin, APIView):
    parser_classes = [MultiPartParser, FormParser]

    @extend_schema(
        tags=["FINANCE"], summary="Confirm a completed procurement payment",
        description=(
            "Records an external payment against an approved REQ reference, with private PDF/JPG/PNG "
            "evidence up to 10 MB. UGX only. The total may not exceed the approved reservation or "
            "request value. Finance cannot confirm their own request. Partial payments set "
            "PARTIALLY_PAID; full settlement sets PAID without changing delivery/approval status. "
            "Transaction references are unique ignoring case. Identical retries return the existing "
            "record (200); conflicting reuse returns 409. Records, status, notifications and audits "
            "commit together; failed confirmations remove newly stored evidence. "
            "Use the requisition's REQ reference for payment confirmation. "
            "The separate purchase-order routes use PO references. The response includes "
            "verified invoice coverage for the cumulative paid amount. If verified invoices "
            "are required, confirmation rejects insufficient coverage."
        ),
        request={"multipart/form-data": PaymentConfirmationSerializer},
        responses={
            201: PaymentConfirmationResponseSerializer, 200: PaymentConfirmationResponseSerializer,
            400: OpenApiTypes.OBJECT, 403: RequisitionErrorSerializer,
            404: RequisitionErrorSerializer, 409: RequisitionErrorSerializer,
        },
    )
    def post(self, request):
        form = PaymentConfirmationSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        payment, created = confirm_completed_payment(form.validated_data, request=request)
        return Response(
            PaymentConfirmationResponseSerializer(payment, context={"request": request}).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class PaymentListView(FinancePaymentAccessMixin, APIView):
    @extend_schema(
        tags=["FINANCE"], operation_id="finance_payments_list", summary="List confirmed procurement payments",
        parameters=[PaymentFilterSerializer], responses={200: PaymentPageSerializer},
    )
    def get(self, request):
        form = PaymentFilterSerializer(data=request.query_params)
        form.is_valid(raise_exception=True)
        payments = self.get_queryset()
        if "requisition" in form.validated_data:
            payments = payments.filter(requisition_id=form.validated_data["requisition"])
        paginator = PageNumberPagination()
        paginator.page_size_query_param = "page_size"
        paginator.max_page_size = 100
        page = paginator.paginate_queryset(payments, request, view=self)
        return paginator.get_paginated_response(PaymentSerializer(page, many=True, context={"request": request}).data)


class PaymentDetailView(FinancePaymentAccessMixin, APIView):
    @extend_schema(tags=["FINANCE"], operation_id="finance_payments_retrieve", summary="Retrieve a confirmed payment", responses={200: PaymentSerializer})
    def get(self, request, pk):
        payment = get_object_or_404(self.get_queryset(), pk=pk)
        return Response(PaymentSerializer(payment, context={"request": request}).data)


class PaymentEvidenceView(FinancePaymentAccessMixin, APIView):
    @extend_schema(tags=["FINANCE"], summary="Download private payment evidence", responses={(200, "application/octet-stream"): OpenApiTypes.BINARY})
    def get(self, request, pk):
        payment = get_object_or_404(self.get_queryset(), pk=pk)
        try:
            evidence = payment.evidence.open("rb")
        except FileNotFoundError:
            raise NotFound("The stored payment evidence could not be found.")
        response = FileResponse(evidence, as_attachment=True, filename=payment.evidence_original_name)
        response["Cache-Control"] = "private, no-store"
        response["X-Content-Type-Options"] = "nosniff"
        return response


class RequisitionAuthorizeExceptionView(RequisitionAccessMixin, APIView):
    permission_classes = [CanAccessFinance, AuditorReadOnly]

    @extend_schema(
        tags=["REQUISITIONS"], operation_id="requisition_authorize_exception",
        summary="Authorize independent Budget Holder exception routing",
        description=(
            "Active Finance/admin users authorize a designated exception route with a reason. "
            "The authorizer cannot be the requester or an assigned first-stage Budget Holder. "
            "Requests without decisions can be rerouted directly; a Budget Holder's "
            "budget-exception referral starts a fresh round while preserving earlier decisions. "
            "The active sequential route must match the purchase type and begin with an assigned "
            "Budget Holder. Authorization is bound to the request contents and route configuration. "
            "It does not approve procurement, increase budget or bypass approval limits. "
            "Use the existing review/approve/reject/return APIs for decisions. Identical retries "
            "return the existing authorization without duplicate notifications or audit records. "
            "Resubmission clears authorization; its audit history is retained."
        ),
        request=ExceptionRouteAuthorizationSerializer,
        responses={200: RequisitionSerializer, 400: RequisitionErrorSerializer,
                   403: RequisitionErrorSerializer, 404: RequisitionErrorSerializer},
    )
    @transaction.atomic
    def post(self, request, pk):
        requisition = self.get_locked_object(pk)
        form = ExceptionRouteAuthorizationSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        requisition, _ = authorize_exception_route(
            requisition, route_id=form.validated_data["workflow_route"],
            reason=form.validated_data["reason"], request=request,
        )
        return Response(RequisitionSerializer(requisition, context={"request": request}).data)


class ExternalApprovalLinkListCreateView(generics.ListCreateAPIView):
    """List external approval links or create a new one (PROC-06).

    Procurement officers generate unique secure links that let external
    approvers review and approve/reject a requisition without logging into
    the dashboard.
    """

    authentication_classes = [SessionAuthentication]
    permission_classes = [CanAccessProcurement, AuditorReadOnly]
    serializer_class = ExternalApprovalLinkSerializer
    pagination_class = PageNumberPagination
    queryset = ExternalApprovalLink.objects.select_related("requisition", "created_by")

    def perform_create(self, serializer):
        serializer.save(created_by=self.request.user)
        record_audit(
            action=AuditLog.Action.CREATE, module=MODULE, request=self.request,
            instance=serializer.instance,
            details="External approval link generated.",
        )


@extend_schema_view(get=extend_schema(tags=["PROCUREMENT"], summary="Review an external approval link"))
class ExternalApprovalLinkDetailView(generics.RetrieveAPIView):
    """Review a single external approval link (PROC-06)."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [CanAccessProcurement, AuditorReadOnly]
    serializer_class = ExternalApprovalLinkSerializer
    queryset = ExternalApprovalLink.objects.select_related("requisition", "created_by")

    def retrieve(self, request, *args, **kwargs):
        link = self.get_object()
        record_audit(
            action=AuditLog.Action.VIEW, module=MODULE, request=request,
            instance=link, details="External approval link reviewed.",
        )
        return Response(self.get_serializer(link).data)


class ExternalApprovalDecisionView(APIView):
    """External approver decision endpoint (PROC-06).

    External approvers use this with a valid token to approve or reject a
    requisition without logging into the dashboard.
    """

    permission_classes = [CanAccessProcurement, AuditorReadOnly]

    @extend_schema(
        tags=["PROCUREMENT"], operation_id="external_approval_decision",
        summary="Approve or reject via secure link",
        description=(
            "External approver submits a decision using the secure token link. "
            "The link must be active (not used and not expired). The decision "
            "and optional reason are recorded atomically with audit and "
            "notification."
        ),
        request=ExternalApprovalDecisionSerializer,
        responses={
            200: ExternalApprovalLinkSerializer,
            400: OpenApiTypes.OBJECT,
            403: OpenApiTypes.OBJECT,
            404: RequisitionErrorSerializer,
        },
    )
    @transaction.atomic
    def post(self, request, token):
        link = get_object_or_404(ExternalApprovalLink.objects.select_related("requisition"), token=token)

        if link.is_used:
            return Response(
                {"detail": "This approval link has already been used."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if link.is_expired:
            return Response(
                {"detail": "This approval link has expired."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        form = ExternalApprovalDecisionSerializer(data=request.data)
        form.is_valid(raise_exception=True)

        link.is_used = True
        link.used_at = timezone.now()
        link.decision = form.validated_data["decision"]
        link.decision_reason = form.validated_data.get("reason", "")
        link.save(
            update_fields=["is_used", "used_at", "decision", "decision_reason", "updated_at"]
        )

        record_audit(
            action=AuditLog.Action.UPDATE, module=MODULE, request=request,
            instance=link,
            details=f"External decision: {link.decision}. Reason: {link.decision_reason}",
            changes={"decision": {"from": None, "to": link.decision}},
        )

        return Response(
            ExternalApprovalLinkSerializer(link, context={"request": request}).data,
            status=status.HTTP_200_OK,
        )


class SolicitationStartEvaluationView(generics.GenericAPIView):
    permission_classes = [CanAccessProcurement, AuditorReadOnly]

    @extend_schema(tags=["RFQ / RFP"], summary="Move submitted quotes to evaluation", request=None, responses={200: OpenApiTypes.OBJECT, 400: OpenApiTypes.OBJECT})
    def post(self, request, pk):
        from django.utils import timezone
        from .sourcing import transition_quote_status
        from notifications.models import NotificationEvent
        solicitation = get_object_or_404(Solicitation, pk=pk)
        if solicitation.status != Solicitation.Status.PUBLISHED or solicitation.closing_at > timezone.now():
            raise ValidationError({"closing_at": "Evaluation can start only after the solicitation closes."})
        ensure_responses_reviewable(solicitation)
        if solicitation.invitation_mode == Solicitation.InvitationMode.DIRECT:
            raise ValidationError({"solicitation": "Review direct responses under Purchase Orders."})
        quotes = SupplierQuote.objects.filter(
            invitation__solicitation=solicitation,
            status=SupplierQuote.Status.SUBMITTED,
        )
        ensure_quote_negotiations_resolved(solicitation.requisition_id)
        changed = 0
        for quote in quotes:
            transition_quote_status(quote, SupplierQuote.Status.UNDER_EVALUATION, request)
            changed += 1
            for account in quote.invitation.supplier.accounts.select_related("user").filter(user__is_active=True):
                notify_user(
                    account.user,
                    event=NotificationEvent.QUOTATION_STATUS_CHANGED,
                    title="Quotation under evaluation",
                    message=f"{quote.reference} moved to UNDER_EVALUATION.",
                    related=quote,
                    deduplication_key=f"quotation-status:{quote.pk}:UNDER_EVALUATION",
                )
            record_audit(
                action=AuditLog.Action.UPDATE,
                module="requisitions",
                request=request,
                instance=quote,
                details=f"{quote.reference} moved to UNDER_EVALUATION.",
            )
        return Response({"changed": changed})


class SolicitationAwardListCreateView(generics.GenericAPIView):
    permission_classes = [CanManageSupplierAwards, AuditorReadOnly]
    serializer_class = AwardCreateSerializer

    @extend_schema(tags=["AWARDS"], summary="List draft and finalized awards", responses={200: AwardSerializer(many=True)})
    def get(self, request, pk):
        solicitation = get_object_or_404(Solicitation, pk=pk)
        return Response(AwardSerializer(Award.objects.filter(solicitation=solicitation), many=True).data)

    @extend_schema(tags=["AWARDS"], summary="Create a draft award", request=AwardCreateSerializer, responses={201: AwardSerializer, 400: OpenApiTypes.OBJECT})
    def post(self, request, pk):
        solicitation = get_object_or_404(Solicitation, pk=pk)
        from .evaluation_routes import check_direct_response, check_award_authority
        check_award_authority(solicitation, request.user)
        if solicitation.effective_status != "CLOSED":
            raise ValidationError({"solicitation": "Only closed solicitations can receive an award."})
        ensure_responses_reviewable(solicitation)
        serializer = AwardCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        quote = serializer.validated_data["winning_quote"]
        if quote.invitation.solicitation_id != solicitation.pk:
            raise ValidationError({"winning_quote": "The quote must belong to this solicitation."})
        evaluation = serializer.validated_data.get("bid_evaluation")
        if solicitation.invitation_mode == Solicitation.InvitationMode.DIRECT:
            check_direct_response(solicitation, request.user)
            evaluation = None
        else:
            recommendations = BidEvaluation.objects.filter(requisition=solicitation.requisition)
            if solicitation.awards.filter(status=Award.Status.FINALIZED).exists():
                raise AwardConflict("This tender already has a finalized award.")
            if solicitation.requisition.solicitations.exclude(pk=pk).exists():
                recommendations = recommendations.filter(solicitation=solicitation)
            latest = recommendations.first()
            if evaluation and evaluation != latest:
                raise ValidationError({"bid_evaluation": "Review the latest evaluation for this tender."})
            evaluation = latest
            if not evaluation or evaluation.recommendation not in ("award", "review"):
                raise ValidationError({"bid_evaluation": "An award recommendation for this sourcing document is required."})
            check_award_authority(solicitation, request.user, evaluation)
        from configuration.models import RecordCodeSequence
        with transaction.atomic():
            RecordCodeSequence.objects.get_or_create(prefix="AWD")
            counter = RecordCodeSequence.objects.select_for_update().get(prefix="AWD")
            counter.value += 1
            counter.save(update_fields=["value"])
            award = Award.objects.create(
                solicitation=solicitation,
                requisition=solicitation.requisition,
                winning_quote=quote,
                bid_evaluation=evaluation,
                justification=serializer.validated_data["justification"],
                awarded_by=request.user,
                reference=f"AWD-{counter.value:04d}",
            )
            record_audit(
                action=AuditLog.Action.CREATE,
                module="requisitions",
                request=request,
                instance=award,
                details=f"Award draft {award.reference} created.",
            )
            from .award_budget import flag_if_over_budget
            flag_if_over_budget(award)
        return Response(AwardSerializer(award).data, status=status.HTTP_201_CREATED)


class SolicitationAwardDetailView(generics.GenericAPIView):
    permission_classes = [CanManageSupplierAwards, AuditorReadOnly]
    serializer_class = AwardSerializer

    @extend_schema(tags=["AWARDS"], summary="Retrieve an award", responses={200: AwardSerializer, 404: OpenApiTypes.OBJECT})
    def get(self, request, pk, award_id):
        award = get_object_or_404(Award, pk=award_id, solicitation_id=pk)
        return Response(AwardSerializer(award).data)


class SolicitationAwardFinalizeView(generics.GenericAPIView):
    permission_classes = [CanManageSupplierAwards, AuditorReadOnly]
    serializer_class = AwardSerializer

    @extend_schema(tags=["AWARDS"], summary="Finalize an award and choose its one follow-on document", request=OpenApiTypes.OBJECT, responses={200: AwardSerializer, 409: OpenApiTypes.OBJECT})
    def post(self, request, pk, award_id):
        from .sourcing import transition_quote_status
        from notifications.models import NotificationEvent
        with transaction.atomic():
            from .evaluation_routes import check_award_authority
            document = get_object_or_404(Solicitation.objects.select_for_update(), pk=pk)
            award = get_object_or_404(Award.objects.select_for_update(), pk=award_id, solicitation=document)
            check_award_authority(document, request.user, award.bid_evaluation)
            if document.invitation_mode != Solicitation.InvitationMode.DIRECT:
                latest = document.bid_evaluations.first()
                if not award.bid_evaluation_id or (latest and latest.pk != award.bid_evaluation_id):
                    raise AwardConflict("A draft based on the latest evaluation is required.")
            if document.awards.filter(status=Award.Status.FINALIZED).exclude(pk=award.pk).exists():
                raise AwardConflict("This tender already has a finalized award.")
            if award.status == Award.Status.FINALIZED:
                raise AwardConflict("Award has already been finalized.")
            if award.solicitation.invitation_mode == Solicitation.InvitationMode.DIRECT:
                from .evaluation_routes import check_direct_response
                check_direct_response(award.solicitation, request.user)
            if award.budget_revision_status == Award.BudgetRevision.PENDING:
                raise AwardConflict("This award is above the approved amount. Finance must approve the higher amount before it is finalized.")
            if award.budget_revision_status == Award.BudgetRevision.REJECTED:
                raise AwardConflict("Finance rejected the higher amount for this award. Revise the request or choose another quote.")
            from .orders import allowed_documents, default_document
            document = request.data.get("next_document") or default_document(award.requisition)
            if document and document not in allowed_documents(award.requisition):
                raise ValidationError({"next_document": "Choose a purchase order or a contract."})
            award.next_document = document
            award.status = Award.Status.FINALIZED
            award.finalized_at = timezone.now()
            award.finalized_by = request.user
            award.save(update_fields=["status", "finalized_at", "finalized_by", "next_document"])
            transition_quote_status(award.winning_quote, SupplierQuote.Status.AWARDED, request)
            winning_user_ids = set(
                award.winning_quote.invitation.supplier.accounts.values_list("user_id", flat=True)
            )
            for quote in SupplierQuote.objects.filter(invitation__solicitation=award.solicitation).exclude(pk=award.winning_quote_id):
                transition_quote_status(quote, SupplierQuote.Status.NOT_SELECTED, request)
                for account in quote.invitation.supplier.accounts.select_related("user").filter(user__is_active=True):
                    notify_user(
                        account.user,
                        event=NotificationEvent.AWARD_FINALIZED,
                        title="Quotation outcome",
                        message=f"Your quotation {quote.reference} was not selected.",
                        related=award,
                        deduplication_key=f"award-not-selected:{award.pk}:{quote.pk}",
                    )
            record_audit(
                action=AuditLog.Action.UPDATE,
                module="requisitions",
                request=request,
                instance=award,
                details=f"Award {award.reference} finalized.",
            )
        for account in award.winning_quote.invitation.supplier.accounts.select_related("user").filter(user__is_active=True):
            notify_user(
                account.user,
                event=NotificationEvent.AWARD_FINALIZED,
                title="Quotation awarded",
                message=f"You won {award.reference}.",
                related=award,
                deduplication_key=f"award-winner:{award.pk}",
            )
        from .award_emails import send_award_outcome_emails
        transaction.on_commit(lambda: send_award_outcome_emails(award))
        procurement_users = users_with_permission(PROCUREMENT_OFFICER_PERMISSION).distinct()
        notify_users(
            procurement_users,
            event="general",
            title="Supplier award finalized",
            message=(
                f"Award {award.reference} for {award.winning_quote.invitation.supplier.name} "
                f"was approved by {request.user.get_full_name() or request.user.get_username()}. "
                "Review the award and prepare the next document."
            ),
            related=award,
        )
        return Response(AwardSerializer(award).data)


class AwardBudgetRevisionQueueView(generics.GenericAPIView):
    """Awards above the approved amount that wait for Finance."""

    serializer_class = AwardSerializer

    @extend_schema(tags=["AWARDS"], summary="List awards waiting for Finance to approve a higher amount",
        responses={200: AwardSerializer(many=True)})
    def get(self, request):
        from shared_auth.grants import has_pms_permission
        if not has_pms_permission(request.user, FINANCE_REVIEW_PERMISSION):
            raise PermissionDenied("Only Finance can see awards waiting for a higher amount.")
        awards = Award.objects.filter(budget_revision_status=Award.BudgetRevision.PENDING).select_related(
            "requisition", "winning_quote__invitation__supplier", "finalized_by", "budget_revision_decided_by",
        ).order_by("awarded_at")
        return Response(AwardSerializer(awards, many=True).data)


class SolicitationAwardBudgetRevisionView(generics.GenericAPIView):
    """Finance approves or rejects an award that is above the approved amount."""

    serializer_class = AwardSerializer

    @extend_schema(tags=["AWARDS"], summary="Approve or reject an award above the approved amount",
        request=OpenApiTypes.OBJECT, responses={200: AwardSerializer, 403: OpenApiTypes.OBJECT, 409: OpenApiTypes.OBJECT})
    def post(self, request, pk, award_id):
        from shared_auth.grants import FINANCE_REVIEW_PERMISSION, has_pms_permission
        if not has_pms_permission(request.user, FINANCE_REVIEW_PERMISSION):
            raise PermissionDenied("Only Finance can approve a higher award amount.")
        decision = request.data.get("decision")
        note = (request.data.get("note") or "").strip()
        if decision not in ("approve", "reject"):
            raise ValidationError({"decision": "Choose approve or reject."})
        if decision == "reject" and not note:
            raise ValidationError({"note": "Give a reason for rejecting the higher amount."})
        with transaction.atomic():
            award = get_object_or_404(Award.objects.select_for_update(), pk=award_id, solicitation_id=pk)
            if award.budget_revision_status != Award.BudgetRevision.PENDING:
                raise AwardConflict("This award is not waiting for a Finance decision.")
            if award.awarded_by_id == request.user.pk:
                raise PermissionDenied("You cannot approve the amount of an award you created.")
            award.budget_revision_status = (
                Award.BudgetRevision.APPROVED if decision == "approve" else Award.BudgetRevision.REJECTED
            )
            award.budget_revision_note = note
            award.budget_revision_decided_by = request.user
            award.budget_revision_decided_at = timezone.now()
            award.save(update_fields=[
                "budget_revision_status", "budget_revision_note",
                "budget_revision_decided_by", "budget_revision_decided_at",
            ])
            record_audit(
                action=AuditLog.Action.UPDATE, module="requisitions", request=request, instance=award,
                details=f"Finance {'approved' if decision == 'approve' else 'rejected'} the higher amount "
                        f"UGX {award.budget_revision_amount:,.0f} for {award.reference}. {note}".strip(),
            )
        notify_users(
            users_with_permission(PROCUREMENT_OFFICER_PERMISSION).distinct(),
            event="general",
            title="Higher award amount " + ("approved" if decision == "approve" else "rejected"),
            message=(
                f"Finance {'approved' if decision == 'approve' else 'rejected'} UGX {award.budget_revision_amount:,.0f} "
                f"for {award.reference}." + (" You can finalize the award." if decision == "approve" else f" Reason: {note}")
            ),
            related=award,
        )
        return Response(AwardSerializer(award).data)


class PurchaseOrderDeliveryUpdateListView(generics.GenericAPIView):
    permission_classes = [CanAccessProcurement | IsStoreManager]
    serializer_class = PurchaseOrderDeliveryUpdateSerializer

    def get_permissions(self):
        if self.request.method == "OPTIONS":
            return [CanAccessProcurement()]
        return super().get_permissions()

    @extend_schema(tags=["PURCHASE ORDER DELIVERY"], summary="List purchase-order delivery updates", responses={200: PurchaseOrderDeliveryUpdateSerializer(many=True)})
    def get(self, request, pk):
        order = get_object_or_404(PurchaseOrder, pk=pk)
        from .models import PurchaseOrderDeliveryUpdate
        return Response(PurchaseOrderDeliveryUpdateSerializer(
            PurchaseOrderDeliveryUpdate.objects.filter(purchase_order=order),
            many=True,
        ).data)


class SolicitationClarificationListView(generics.GenericAPIView):
    permission_classes = [CanAccessProcurement, AuditorReadOnly]
    serializer_class = SolicitationClarificationSerializer

    @extend_schema(tags=["RFQ CLARIFICATIONS"], summary="List RFQ clarifications", responses={200: SolicitationClarificationSerializer(many=True)})
    def get(self, request, pk):
        from .models import Solicitation, SolicitationClarification

        solicitation = get_object_or_404(Solicitation, pk=pk)
        return Response(
            SolicitationClarificationSerializer(
                SolicitationClarification.objects.filter(solicitation=solicitation),
                many=True,
            ).data
        )


class SolicitationClarificationRespondView(generics.GenericAPIView):
    permission_classes = [CanAccessProcurement, AuditorReadOnly]
    serializer_class = SolicitationClarificationResponseSerializer

    @extend_schema(tags=["RFQ CLARIFICATIONS"], summary="Respond to an RFQ clarification", request=SolicitationClarificationResponseSerializer, responses={200: SolicitationClarificationSerializer, 400: OpenApiTypes.OBJECT})
    def patch(self, request, pk, cid):
        from .models import Solicitation, SolicitationClarification
        from notifications.models import NotificationEvent
        from notifications.services import notify_users, notify_user

        solicitation = get_object_or_404(Solicitation, pk=pk)
        with transaction.atomic():
            clarification = get_object_or_404(
                SolicitationClarification.objects.select_for_update(),
                pk=cid,
                solicitation=solicitation,
            )
            serializer = SolicitationClarificationResponseSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            clarification.answer = serializer.validated_data["answer"]
            clarification.answered_by = request.user
            clarification.answered_at = timezone.now()
            clarification.published_at = timezone.now()
            clarification.shared_with_all_invitees = serializer.validated_data["shared_with_all_invitees"]
            clarification.save(
                update_fields=[
                    "answer",
                    "answered_by",
                    "answered_at",
                    "published_at",
                    "shared_with_all_invitees",
                ]
            )
            record_audit(
                action=AuditLog.Action.UPDATE,
                module="requisitions",
                request=request,
                instance=clarification,
                details=f"{solicitation.reference} clarification answered.",
            )
        notify_user(
            clarification.asked_by,
            event=NotificationEvent.RFQ_CLARIFICATION_ANSWER,
            title="RFQ clarification answered",
            message=f"GreenHill answered your clarification on {solicitation.reference}.",
            related=clarification,
            deduplication_key=f"rfq-clarification-answer:{clarification.pk}",
        )
        if clarification.shared_with_all_invitees:
            supplier_users = []
            for invitation in solicitation.invitations.select_related("supplier").all():
                supplier_users.extend(
                    account.user for account in invitation.supplier.accounts.select_related("user").filter(user__is_active=True)
                )
            notify_users(
                supplier_users,
                event=NotificationEvent.RFQ_CLARIFICATION_ANSWER,
                title="Shared RFQ clarification answer",
                message=f"A clarification answer was published for {solicitation.reference}.",
                related=clarification,
                deduplication_key=f"rfq-clarification-shared:{clarification.pk}",
            )
        return Response(SolicitationClarificationSerializer(clarification).data)


class PurchaseOrderListView(generics.GenericAPIView):
    permission_classes = [CanAccessProcurement | IsStoreManager | CanAccessFinance]
    serializer_class = PurchaseOrderSerializer

    def get_permissions(self):
        if self.request.method != "GET":
            return [CanAccessProcurement(), AuditorReadOnly()]
        return super().get_permissions()

    @extend_schema(
        tags=["PURCHASE ORDERS"],
        summary="List purchase orders",
        responses={200: PurchaseOrderSerializer(many=True)},
    )
    def get(self, request):
        from .models import PurchaseOrderDeliveryUpdate

        orders = PurchaseOrder.objects.select_related(
            "requisition", "supplier", "quote", "generated_by", "dispatched_by"
        ).prefetch_related(Prefetch(
            "delivery_updates", queryset=PurchaseOrderDeliveryUpdate.objects.all()[:1],
            to_attr="_latest_delivery_updates",
        ))
        if not CanAccessProcurement().has_permission(request, self):
            if is_cfo(request.user):
                orders = orders.filter(PurchaseOrder.cfo_visible_q())
            elif CanAccessFinance().has_permission(request, self):
                orders = orders.filter(signing_state="SIGNED", delivery_status="SENT", distribution_recipient_ids__contains=[request.user.pk])
            elif IsStoreManager().has_permission(request, self):
                orders = orders.filter(Q(signing_state="UNSIGNED", delivery_status="SENT") | Q(signing_state="SIGNED", delivery_status="SENT", distribution_recipient_ids__contains=[request.user.pk]))
        supplier = request.query_params.get("supplier", "").strip()
        if supplier:
            if not supplier.isdecimal():
                raise ValidationError({"supplier": "Choose a valid supplier."})
            orders = orders.filter(supplier_id=int(supplier))
        department = request.query_params.get("department", "").strip()
        if department:
            if not department.isdecimal():
                raise ValidationError({"department": "Choose a valid department."})
            orders = orders.filter(requisition__department_id=int(department))
        date_from = request.query_params.get("date_from", "").strip()
        date_to = request.query_params.get("date_to", "").strip()
        if date_from:
            try:
                orders = orders.filter(generated_at__date__gte=date_from)
            except Exception:
                raise ValidationError({"date_from": "Use a valid ISO date (YYYY-MM-DD)."})
        if date_to:
            try:
                orders = orders.filter(generated_at__date__lte=date_to)
            except Exception:
                raise ValidationError({"date_to": "Use a valid ISO date (YYYY-MM-DD)."})
        search = request.query_params.get("search", "").strip()
        if search:
            po_number = None
            if search.upper().startswith("PO-"):
                try:
                    po_number = int(search[3:].strip())
                except ValueError:
                    po_number = None
            search_filter = Q(supplier_name__icontains=search)
            if po_number is not None:
                search_filter |= Q(pk=po_number)
            search_filter |= Q(requisition__title__icontains=search)
            orders = orders.filter(search_filter)
        status_filter = request.query_params.get("status", "").strip().upper()
        if status_filter:
            receiving = PurchaseOrder.ReceivingStatus
            if status_filter == "DISPUTED":
                orders = orders.filter(disputed_at__isnull=False)
            else:
                orders = orders.filter(disputed_at__isnull=True)
                if status_filter in (receiving.PARTIALLY_RECEIVED, receiving.RECEIVED):
                    orders = orders.filter(receiving_status=status_filter)
                elif status_filter in ("ACKNOWLEDGED", "DISPATCHED", "GENERATED"):
                    orders = orders.filter(receiving_status=receiving.NOT_RECEIVED)
                    if status_filter == "ACKNOWLEDGED":
                        orders = orders.filter(acknowledged_at__isnull=False)
                    else:
                        orders = orders.filter(acknowledged_at__isnull=True)
                        if status_filter == "DISPATCHED":
                            orders = orders.filter(delivery_status=PurchaseOrder.DeliveryStatus.SENT)
                        else:
                            orders = orders.exclude(delivery_status=PurchaseOrder.DeliveryStatus.SENT)
                else:
                    raise ValidationError({
                        "status": "Choose GENERATED, DISPATCHED, ACKNOWLEDGED, PARTIALLY_RECEIVED, RECEIVED, or DISPUTED.",
                    })
        paginator = PageNumberPagination()
        paginator.page_size_query_param = "page_size"
        paginator.max_page_size = 100
        page = paginator.paginate_queryset(orders, request, view=self)
        if CanAccessProcurement().has_permission(request, self) or CanAccessFinance().has_permission(request, self):
            serializer = PurchaseOrderSerializer(page, many=True, context={"request": request})
        else:
            serializer = StoreManagerPurchaseOrderSerializer(page, many=True, context={"request": request})
        return paginator.get_paginated_response(serializer.data)


class PurchaseOrderDetailView(generics.GenericAPIView):
    permission_classes = [CanAccessProcurement | IsStoreManager | CanAccessFinance]
    serializer_class = PurchaseOrderSerializer

    def get_permissions(self):
        if self.request.method != "GET":
            return [CanAccessProcurement(), AuditorReadOnly()]
        return super().get_permissions()

    @extend_schema(
        tags=["PURCHASE ORDERS"],
        summary="Retrieve a purchase order",
        responses={200: PurchaseOrderSerializer, 404: RequisitionErrorSerializer},
    )
    def get(self, request, pk):
        order = get_object_or_404(
            PurchaseOrder.objects.select_related(
                "requisition", "supplier", "quote", "generated_by", "dispatched_by"
            ),
            pk=pk,
        )
        if not CanAccessProcurement().has_permission(request, self) and CanAccessFinance().has_permission(request, self):
            cfo = is_cfo(request.user)
            if not ((cfo and order.visible_to_cfo) or (order.signing_state == "SIGNED" and order.delivery_status == "SENT" and request.user.pk in order.distribution_recipient_ids)):
                raise PermissionDenied("This purchase order has not been shared with you.")
        elif not CanAccessProcurement().has_permission(request, self) and IsStoreManager().has_permission(request, self):
            if order.delivery_status != "SENT" or (order.signing_state == "SIGNED" and request.user.pk not in order.distribution_recipient_ids):
                raise PermissionDenied("This purchase order has not been shared with you.")
        if CanAccessProcurement().has_permission(request, self) or CanAccessFinance().has_permission(request, self):
            data = PurchaseOrderSerializer(order, context={"request": request}).data
        else:
            data = StoreManagerPurchaseOrderSerializer(order, context={"request": request}).data
        return Response(data, status=status.HTTP_200_OK)

    @extend_schema(
        tags=["PURCHASE ORDERS"],
        summary="Edit a purchase order before goods are received",
        request=PurchaseOrderUpdateSerializer,
        responses={200: PurchaseOrderSerializer, 400: OpenApiTypes.OBJECT},
    )
    def patch(self, request, pk):
        from .orders import edit_purchase_order
        from .serializers import PurchaseOrderUpdateSerializer

        serializer = PurchaseOrderUpdateSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        order = edit_purchase_order(pk, serializer.validated_data, request)
        return Response(PurchaseOrderSerializer(order, context={"request": request}).data)


class RequisitionPurchaseOrderGenerateView(generics.GenericAPIView):
    permission_classes = [CanAccessProcurement, AuditorReadOnly]
    serializer_class = PurchaseOrderSerializer

    @extend_schema(
        tags=["PURCHASE ORDERS"],
        summary="Generate a purchase order for a requisition",
        request=PurchaseOrderSerializer,
        responses={201: PurchaseOrderSerializer, 400: OpenApiTypes.OBJECT},
    )
    def post(self, request, pk):
        from .orders import generate_purchase_order

        data = dict(request.data)
        data["requisition"] = pk
        serializer = PurchaseOrderSerializer(data=data)
        serializer.is_valid(raise_exception=True)
        order = generate_purchase_order(serializer.validated_data, request)
        return Response(PurchaseOrderSerializer(order).data, status=status.HTTP_201_CREATED)


class PurchaseOrderTemplateView(generics.GenericAPIView):
    permission_classes = [CanAccessProcurement]

    def get(self, request, pk):
        from django.http import HttpResponse
        from .purchase_order_template import purchase_order_workbook

        order = get_object_or_404(PurchaseOrder, pk=pk)
        document = order.uploaded_document or purchase_order_workbook(order)
        response = HttpResponse(
            document,
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        response["Content-Disposition"] = f'attachment; filename="{order.reference}.xlsx"'
        return response


class PurchaseOrderDispatchView(generics.GenericAPIView):
    permission_classes = [CanAccessProcurement, AuditorReadOnly]
    serializer_class = PurchaseOrderSerializer

    @extend_schema(
        tags=["PURCHASE ORDERS"],
        summary="Dispatch a purchase order",
        request=None,
        responses={200: PurchaseOrderSerializer, 400: OpenApiTypes.OBJECT},
    )
    def post(self, request, pk):
        from .orders import dispatch_purchase_order

        order = get_object_or_404(PurchaseOrder, pk=pk)
        dispatch_purchase_order(order, request, request.data.get("recipients", []))
        order.refresh_from_db()
        return Response(PurchaseOrderSerializer(order).data, status=status.HTTP_200_OK)
