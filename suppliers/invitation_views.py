from django.db.models import OuterRef, Q, Subquery
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.utils.decorators import method_decorator
from drf_spectacular.utils import extend_schema
from rest_framework import generics, serializers, status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle

from audit.models import AuditLog
from audit.services import record_audit
from core.permissions import AuditorReadOnly, CanAccessProcurement
from requisitions.models import Solicitation, SolicitationInvitation

from .models import SupplierRegistrationInvitation
from .registration_invitations import (
    invitation_for_token,
    issue_registration_invitation,
    revoke_registration_invitation,
)


class InvitationCreateSerializer(serializers.Serializer):
    email = serializers.EmailField(max_length=254)
    company_name = serializers.CharField(max_length=255, required=False, allow_blank=True)
    solicitation = serializers.PrimaryKeyRelatedField(
        queryset=Solicitation.objects.all(), allow_null=True, required=False,
    )

    def validate_email(self, value):
        return value.strip().lower()


class InvitationSerializer(serializers.ModelSerializer):
    status = serializers.ChoiceField(source="effective_status", choices=SupplierRegistrationInvitation.Status.choices)
    invited_by_name = serializers.SerializerMethodField()
    registered_supplier_status = serializers.CharField(source="registered_supplier.status", allow_null=True)
    rfq_invitation_status = serializers.CharField(allow_null=True, default=None)

    class Meta:
        model = SupplierRegistrationInvitation
        fields = (
            "id", "email", "company_name", "invited_by",
            "invited_by_name", "solicitation", "status", "expires_at", "email_sent_at",
            "last_error", "registered_supplier", "registered_supplier_status", "rfq_invitation_status", "created_at", "updated_at",
        )
        read_only_fields = fields

    def get_invited_by_name(self, invitation) -> str:
        return invitation.invited_by.get_full_name() or invitation.invited_by.get_username()


class InvitationIssuedSerializer(InvitationSerializer):
    link = serializers.CharField()
    email_sent = serializers.BooleanField()

    class Meta(InvitationSerializer.Meta):
        fields = InvitationSerializer.Meta.fields + ("link", "email_sent")
        read_only_fields = fields


class InvitationLookupSerializer(serializers.Serializer):
    email = serializers.EmailField()
    company_name = serializers.CharField(allow_blank=True)


class InvitationFiltersSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=SupplierRegistrationInvitation.Status.choices, required=False)
    solicitation = serializers.IntegerField(min_value=1, required=False)
    q = serializers.CharField(max_length=254, allow_blank=True, required=False)


class InvitationPageSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = InvitationSerializer(many=True)


def invitation_issued_response(invitation, link, sent, *, status_code):
    data = InvitationSerializer(invitation).data
    return Response({**data, "link": link, "email_sent": sent}, status=status_code,
                    headers={"Cache-Control": "no-store"})


class SupplierInvitationListView(generics.GenericAPIView):
    permission_classes = [CanAccessProcurement, AuditorReadOnly]
    serializer_class = InvitationSerializer

    @extend_schema(tags=["SUPPLIERS"], parameters=[InvitationFiltersSerializer],
                   responses=InvitationPageSerializer)
    def get(self, request):
        filters = InvitationFiltersSerializer(data=request.query_params)
        filters.is_valid(raise_exception=True)
        query = filters.validated_data
        deliveries = SolicitationInvitation.objects.filter(
            solicitation_id=OuterRef("solicitation_id"), supplier_id=OuterRef("registered_supplier_id"),
        )
        invitations = SupplierRegistrationInvitation.objects.select_related(
            "invited_by", "registered_supplier",
        ).annotate(rfq_invitation_status=Subquery(deliveries.values("delivery_status")[:1]))
        if query.get("q"):
            invitations = invitations.filter(Q(email__icontains=query["q"]) | Q(company_name__icontains=query["q"]))
        if "solicitation" in query:
            invitations = invitations.filter(solicitation_id=query["solicitation"])
        if "status" in query:
            state = query["status"]
            now = timezone.now()
            if state == SupplierRegistrationInvitation.Status.EXPIRED:
                invitations = invitations.filter(Q(status=state) | Q(status="PENDING", expires_at__lte=now))
            elif state == SupplierRegistrationInvitation.Status.PENDING:
                invitations = invitations.filter(status=state, expires_at__gt=now)
            else:
                invitations = invitations.filter(status=state)
        page = self.paginate_queryset(invitations)
        record_audit(action=AuditLog.Action.VIEW, module="suppliers", request=request,
                     details="Supplier registration invitations listed.")
        return self.get_paginated_response(InvitationSerializer(page, many=True).data)

    @extend_schema(tags=["SUPPLIERS"], request=InvitationCreateSerializer,
                   responses={201: InvitationIssuedSerializer})
    def post(self, request):
        serializer = InvitationCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        invitation, link, sent = issue_registration_invitation(request, data=serializer.validated_data)
        return invitation_issued_response(invitation, link, sent, status_code=status.HTTP_201_CREATED)


class SupplierInvitationResendView(generics.GenericAPIView):
    permission_classes = [CanAccessProcurement, AuditorReadOnly]
    serializer_class = InvitationIssuedSerializer

    @extend_schema(tags=["SUPPLIERS"], request=None, responses=InvitationIssuedSerializer)
    def post(self, request, pk):
        invitation, link, sent = issue_registration_invitation(request, pk=pk)
        return invitation_issued_response(invitation, link, sent, status_code=status.HTTP_200_OK)


class SupplierInvitationRevokeView(generics.GenericAPIView):
    permission_classes = [CanAccessProcurement, AuditorReadOnly]
    serializer_class = InvitationSerializer

    @extend_schema(tags=["SUPPLIERS"], request=None, responses=InvitationSerializer)
    def post(self, request, pk):
        return Response(InvitationSerializer(revoke_registration_invitation(pk, request)).data)


@method_decorator(never_cache, name="dispatch")
class SupplierInvitationLookupView(generics.GenericAPIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "supplier_invitation_lookup"
    serializer_class = InvitationLookupSerializer

    @extend_schema(tags=["SUPPLIERS"], responses={200: InvitationLookupSerializer})
    def get(self, request, token):
        from .public_tender import PREFIX, public_tender
        if token.startswith(PREFIX):
            tender = public_tender(token)
            return Response({"email": "", "company_name": "", "public_tender": True,
                             "tender_title": tender.title or tender.reference})
        return Response(InvitationLookupSerializer(invitation_for_token(token)).data)
