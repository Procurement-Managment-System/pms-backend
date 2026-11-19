from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import generics, status
from rest_framework.authentication import SessionAuthentication
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response
from rest_framework.views import APIView

from audit.models import AuditLog
from audit.services import record_audit
from core.permissions import IsSystemAdmin

from .models import EvaluationAccessToken, EvaluationCommitteeMember, SupplierEvaluation, EvaluationConflictOfInterestDeclaration
from .permissions import (
    EvaluationConflictOfInterestDeclarationPermission,
    IsEvaluationCommitteeMember,
    IsEvaluationCommitteeMemberOrAdmin,
    IsNotSupplierOrStoreManager,
)
from .serializers import (  # noqa: F401
    EvaluationAccessTokenSerializer,
    EvaluationCommitteeMemberSerializer,
    SupplierEvaluationSerializer,
    EvaluationConflictOfInterestDeclarationSerializer,
    TechnicalSubmissionScoreSerializer,
    CommercialSubmissionScoreSerializer,
)


class EvaluationTokenMixin:
    """Resolve the access token from the URL and attach the committee member
    to the request so the view can scope queries to that member."""

    def _resolve_member(self, token):
        try:
            token_obj = EvaluationAccessToken.objects.select_related(
                "committee_member"
            ).get(token=token)
        except EvaluationAccessToken.DoesNotExist:
            raise NotFound("Invalid evaluation access token.")
        if not token_obj.is_valid:
            if token_obj.is_used:
                raise PermissionDenied(
                    "This evaluation access token has already been used."
                )
            if token_obj.is_expired:
                raise PermissionDenied(
                    "This evaluation access token has expired."
                )
            raise PermissionDenied("This evaluation access token is not active.")
        return token_obj.committee_member


class SupplierEvaluationListCreateView(EvaluationTokenMixin, generics.ListCreateAPIView):
    """List or create supplier evaluations for a committee member.

    The committee member is identified by the access token in the URL,
    so no full system account is required.
    """

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsNotSupplierOrStoreManager]
    serializer_class = SupplierEvaluationSerializer
    pagination_class = PageNumberPagination

    @extend_schema(
        tags=["EVALUATIONS"],
        summary="List committee member's supplier evaluations",
        parameters=[
            OpenApiParameter(
                "token",
                OpenApiTypes.UUID,
                location=OpenApiParameter.PATH,
                description="Secure access token for the committee member.",
            ),
        ],
        responses={200: SupplierEvaluationSerializer(many=True)},
    )
    def get(self, request, token):
        member = self._resolve_member(token)
        request.evaluation_committee_member = member
        queryset = SupplierEvaluation.objects.filter(
            committee_member=member
        ).select_related("committee_member", "supplier")
        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = self.get_serializer(queryset, many=True)
        record_audit(
            action=AuditLog.Action.VIEW,
            module="evaluations",
            request=request,
            instance=member,
            details="Listed supplier evaluations.",
        )
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        tags=["EVALUATIONS"],
        summary="Submit a supplier evaluation",
        parameters=[
            OpenApiParameter(
                "token",
                OpenApiTypes.UUID,
                location=OpenApiParameter.PATH,
                description="Secure access token for the committee member.",
            ),
        ],
        request=SupplierEvaluationSerializer,
        responses={
            201: SupplierEvaluationSerializer,
            400: OpenApiTypes.OBJECT,
            403: OpenApiTypes.OBJECT,
        },
    )
    def post(self, request, token):
        member = self._resolve_member(token)
        request.evaluation_committee_member = member
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        instance = serializer.save(committee_member=member)
        record_audit(
            action=AuditLog.Action.CREATE,
            module="evaluations",
            request=request,
            instance=instance,
            details="Submitted supplier evaluation.",
        )
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    def get_queryset(self):
        member = getattr(self.request, "evaluation_committee_member", None)
        if member is None:
            return SupplierEvaluation.objects.none()
        return SupplierEvaluation.objects.filter(committee_member=member).select_related(
            "committee_member", "supplier"
        )


class SupplierEvaluationDetailView(EvaluationTokenMixin, generics.RetrieveAPIView):
    """Retrieve a single supplier evaluation owned by the committee member."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsNotSupplierOrStoreManager]
    serializer_class = SupplierEvaluationSerializer

    @extend_schema(
        tags=["EVALUATIONS"],
        summary="Retrieve a supplier evaluation",
        parameters=[
            OpenApiParameter(
                "token",
                OpenApiTypes.UUID,
                location=OpenApiParameter.PATH,
                description="Secure access token for the committee member.",
            ),
            OpenApiParameter(
                "pk",
                OpenApiTypes.INT,
                location=OpenApiParameter.PATH,
                description="Evaluation ID.",
            ),
        ],
        responses={
            200: SupplierEvaluationSerializer,
            403: OpenApiTypes.OBJECT,
            404: OpenApiTypes.OBJECT,
        },
    )
    def get(self, request, token, pk):
        member = self._resolve_member(token)
        request.evaluation_committee_member = member
        try:
            evaluation = SupplierEvaluation.objects.select_related(
                "committee_member", "supplier"
            ).get(pk=pk, committee_member=member)
        except SupplierEvaluation.DoesNotExist:
            raise NotFound("Evaluation not found.")
        record_audit(
            action=AuditLog.Action.VIEW,
            module="evaluations",
            request=request,
            instance=evaluation,
            details="Reviewed supplier evaluation.",
        )
        return Response(self.get_serializer(evaluation).data, status=status.HTTP_200_OK)


class EvaluationCommitteeMemberListCreateView(APIView):
    """Admin: list or create evaluation committee members."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsSystemAdmin]

    @extend_schema(
        tags=["EVALUATIONS"],
        summary="List committee members (admin)",
        responses={200: EvaluationCommitteeMemberSerializer(many=True)},
    )
    def get(self, request):
        members = EvaluationCommitteeMember.objects.order_by("email", "pk")
        serializer = EvaluationCommitteeMemberSerializer(members, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        tags=["EVALUATIONS"],
        summary="Create a committee member (admin)",
        request=EvaluationCommitteeMemberSerializer,
        responses={201: EvaluationCommitteeMemberSerializer, 400: OpenApiTypes.OBJECT},
    )
    def post(self, request):
        serializer = EvaluationCommitteeMemberSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        instance = serializer.save()
        record_audit(
            action=AuditLog.Action.CREATE,
            module="evaluations",
            request=request,
            instance=instance,
            details="Created evaluation committee member.",
        )
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class EvaluationAccessTokenListCreateView(APIView):
    """Admin: list or create access tokens for committee members."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsSystemAdmin]

    @extend_schema(
        tags=["EVALUATIONS"],
        summary="List access tokens (admin)",
        responses={200: EvaluationAccessTokenSerializer(many=True)},
    )
    def get(self, request):
        tokens = EvaluationAccessToken.objects.select_related(
            "committee_member"
        ).order_by("-created_at")
        serializer = EvaluationAccessTokenSerializer(tokens, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        tags=["EVALUATIONS"],
        summary="Create an access token (admin)",
        request=EvaluationAccessTokenSerializer,
        responses={
            201: EvaluationAccessTokenSerializer,
            400: OpenApiTypes.OBJECT,
        },
    )
    def post(self, request):
        serializer = EvaluationAccessTokenSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        instance = serializer.save()
        record_audit(
            action=AuditLog.Action.CREATE,
            module="evaluations",
            request=request,
            instance=instance,
            details="Created evaluation access token.",
        )
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class EvaluationConflictOfInterestDeclarationListCreateView(EvaluationTokenMixin, generics.ListCreateAPIView):
    """List or create conflict-of-interest declarations for a committee member.

    The committee member is identified by the access token in the URL.
    """

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsEvaluationCommitteeMemberOrAdmin]
    serializer_class = EvaluationConflictOfInterestDeclarationSerializer
    pagination_class = PageNumberPagination

    @extend_schema(
        tags=["EVALUATIONS"],
        summary="List COI declarations (admin) or own declarations",
        parameters=[
            OpenApiParameter(
                "token",
                OpenApiTypes.UUID,
                location=OpenApiParameter.PATH,
                description="Secure access token for the committee member.",
            ),
        ],
        responses={
            200: EvaluationConflictOfInterestDeclarationSerializer(many=True),
            403: OpenApiTypes.OBJECT,
        },
    )
    def get(self, request, token):
        member = self._resolve_member(token)
        request.evaluation_committee_member = member
        # If admin, show all; if committee member, show only own
        if request.user and (request.user.is_staff or request.user.is_superuser):
            queryset = EvaluationConflictOfInterestDeclaration.objects.select_related(
                "committee_member", "supplier"
            ).order_by("-declared_at", "-pk")
        else:
            queryset = EvaluationConflictOfInterestDeclaration.objects.filter(
                committee_member=member
            ).select_related("committee_member", "supplier")
        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        tags=["EVALUATIONS"],
        summary="Create a COI declaration",
        request=EvaluationConflictOfInterestDeclarationSerializer,
        responses={
            201: EvaluationConflictOfInterestDeclarationSerializer,
            400: OpenApiTypes.OBJECT,
            403: OpenApiTypes.OBJECT,
        },
    )
    def post(self, request, token):
        member = self._resolve_member(token)
        request.evaluation_committee_member = member
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        instance = serializer.save()
        record_audit(
            action=AuditLog.Action.CREATE,
            module="evaluations",
            request=request,
            instance=instance,
            details="Created conflict-of-interest declaration.",
        )
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    def get_queryset(self):
        member = getattr(self.request, "evaluation_committee_member", None)
        if member is None:
            return EvaluationConflictOfInterestDeclaration.objects.none()
        return EvaluationConflictOfInterestDeclaration.objects.filter(
            committee_member=member
        ).select_related("committee_member", "supplier")


class EvaluationConflictOfInterestDeclarationDetailView(generics.RetrieveUpdateAPIView):
    """Retrieve or update a conflict-of-interest declaration."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsEvaluationCommitteeMemberOrAdmin]
    serializer_class = EvaluationConflictOfInterestDeclarationSerializer

    @extend_schema(
        tags=["EVALUATIONS"],
        summary="Retrieve or update a COI declaration",
        parameters=[
            OpenApiParameter(
                "token",
                OpenApiTypes.UUID,
                location=OpenApiParameter.PATH,
                description="Secure access token for the committee member.",
            ),
            OpenApiParameter(
                "pk",
                OpenApiTypes.INT,
                location=OpenApiParameter.PATH,
                description="COI Declaration ID.",
            ),
        ],
        responses={
            200: EvaluationConflictOfInterestDeclarationSerializer,
            403: OpenApiTypes.OBJECT,
            404: OpenApiTypes.OBJECT,
        },
    )
    def get_object(self):
        token = self.kwargs.get("token")
        pk = self.kwargs.get("pk")
        member = self._resolve_member(token)
        request.evaluation_committee_member = member
        try:
            return EvaluationConflictOfInterestDeclaration.objects.select_related(
                "committee_member", "supplier"
            ).get(pk=pk, committee_member=member)
        except EvaluationConflictOfInterestDeclaration.DoesNotExist:
            raise NotFound("COI declaration not found.")


class TechnicalSubmissionScoreListCreateView(EvaluationTokenMixin, generics.ListCreateAPIView):
    """List or create technical submission scores for a committee member.

    The committee member is identified by the access token in the URL.
    """

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsEvaluationCommitteeMemberOrAdmin]
    serializer_class = TechnicalSubmissionScoreSerializer
    pagination_class = PageNumberPagination

    @extend_schema(
        tags=["EVALUATIONS"],
        summary="List technical submission scores (admin) or own scores",
        parameters=[
            OpenApiParameter(
                "token",
                OpenApiTypes.UUID,
                location=OpenApiParameter.PATH,
                description="Secure access token for the committee member.",
            ),
        ],
        responses={
            200: TechnicalSubmissionScoreSerializer(many=True),
            403: OpenApiTypes.OBJECT,
        },
    )
    def get(self, request, token):
        member = self._resolve_member(token)
        request.evaluation_committee_member = member
        # If admin, show all; if committee member, show only own
        if request.user and (request.user.is_staff or request.user.is_superuser):
            queryset = TechnicalSubmissionScore.objects.select_related(
                "committee_member", "supplier"
            ).order_by("-updated_at", "-pk")
        else:
            queryset = TechnicalSubmissionScore.objects.filter(
                committee_member=member
            ).select_related("committee_member", "supplier")
        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        tags=["EVALUATIONS"],
        summary="Create a technical submission score",
        request=TechnicalSubmissionScoreSerializer,
        responses={
            201: TechnicalSubmissionScoreSerializer,
            400: OpenApiTypes.OBJECT,
            403: OpenApiTypes.OBJECT,
        },
    )
    def post(self, request, token):
        member = self._resolve_member(token)
        request.evaluation_committee_member = member
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        instance = serializer.save()
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    def get_queryset(self):
        member = getattr(self.request, "evaluation_committee_member", None)
        if member is None:
            return TechnicalSubmissionScore.objects.none()
        return TechnicalSubmissionScore.objects.filter(
            committee_member=member
        ).select_related("committee_member", "supplier")


class TechnicalSubmissionScoreDetailView(generics.RetrieveUpdateAPIView):
    """Retrieve or update a technical submission score."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsEvaluationCommitteeMemberOrAdmin]
    serializer_class = TechnicalSubmissionScoreSerializer

    @extend_schema(
        tags=["EVALUATIONS"],
        summary="Retrieve or update a technical submission score",
        parameters=[
            OpenApiParameter(
                "token",
                OpenApiTypes.UUID,
                location=OpenApiParameter.PATH,
                description="Secure access token for the committee member.",
            ),
            OpenApiParameter(
                "pk",
                OpenApiTypes.INT,
                location=OpenApiParameter.PATH,
                description="Technical Submission Score ID.",
            ),
        ],
        responses={
            200: TechnicalSubmissionScoreSerializer,
            403: OpenApiTypes.OBJECT,
            404: OpenApiTypes.OBJECT,
        },
    )
    def get_object(self):
        token = self.kwargs.get("token")
        pk = self.kwargs.get("pk")
        member = self._resolve_member(token)
        request.evaluation_committee_member = member
        try:
            return TechnicalSubmissionScore.objects.select_related(
                "committee_member", "supplier"
            ).get(pk=pk, committee_member=member)
        except TechnicalSubmissionScore.DoesNotExist:
            raise NotFound("Technical submission score not found.")


class CommercialSubmissionScoreListCreateView(EvaluationTokenMixin, generics.ListCreateAPIView):
    """List or create commercial submission scores for a committee member.

    The committee member is identified by the access token in the URL.
    """

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsEvaluationCommitteeMemberOrAdmin]
    serializer_class = CommercialSubmissionScoreSerializer
    pagination_class = PageNumberPagination

    @extend_schema(
        tags=["EVALUATIONS"],
        summary="List commercial submission scores (admin) or own scores",
        parameters=[
            OpenApiParameter(
                "token",
                OpenApiTypes.UUID,
                location=OpenApiParameter.PATH,
                description="Secure access token for the committee member.",
            ),
        ],
        responses={
            200: CommercialSubmissionScoreSerializer(many=True),
            403: OpenApiTypes.OBJECT,
        },
    )
    def get(self, request, token):
        member = self._resolve_member(token)
        request.evaluation_committee_member = member
        # If admin, show all; if committee member, show only own
        if request.user and (request.user.is_staff or request.user.is_superuser):
            queryset = CommercialSubmissionScore.objects.select_related(
                "committee_member", "supplier"
            ).order_by("-updated_at", "-pk")
        else:
            queryset = CommercialSubmissionScore.objects.filter(
                committee_member=member
            ).select_related("committee_member", "supplier")
        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        tags=["EVALUATIONS"],
        summary="Create a commercial submission score",
        request=CommercialSubmissionScoreSerializer,
        responses={
            201: CommercialSubmissionScoreSerializer,
            400: OpenApiTypes.OBJECT,
            403: OpenApiTypes.OBJECT,
        },
    )
    def post(self, request, token):
        member = self._resolve_member(token)
        request.evaluation_committee_member = member
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        instance = serializer.save()
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    def get_queryset(self):
        member = getattr(self.request, "evaluation_committee_member", None)
        if member is None:
            return CommercialSubmissionScore.objects.none()
        return CommercialSubmissionScore.objects.filter(
            committee_member=member
        ).select_related("committee_member", "supplier")


class CommercialSubmissionScoreDetailView(generics.RetrieveUpdateAPIView):
    """Retrieve or update a commercial submission score."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsEvaluationCommitteeMemberOrAdmin]
    serializer_class = CommercialSubmissionScoreSerializer

    @extend_schema(
        tags=["EVALUATIONS"],
        summary="Retrieve or update a commercial submission score",
        parameters=[
            OpenApiParameter(
                "token",
                OpenApiTypes.UUID,
                location=OpenApiParameter.PATH,
                description="Secure access token for the committee member.",
            ),
            OpenApiParameter(
                "pk",
                OpenApiTypes.INT,
                location=OpenApiParameter.PATH,
                description="Commercial Submission Score ID.",
            ),
        ],
        responses={
            200: CommercialSubmissionScoreSerializer,
            403: OpenApiTypes.OBJECT,
            404: OpenApiTypes.OBJECT,
        },
    )
    def get_object(self):
        token = self.kwargs.get("token")
        pk = self.kwargs.get("pk")
        member = self._resolve_member(token)
        request.evaluation_committee_member = member
        try:
            return CommercialSubmissionScore.objects.select_related(
                "committee_member", "supplier"
            ).get(pk=pk, committee_member=member)
        except CommercialSubmissionScore.DoesNotExist:
            raise NotFound("Commercial submission score not found.")
