from django.db.models import Q
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import generics, status
from rest_framework.exceptions import NotFound, ValidationError, PermissionDenied
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response
from rest_framework.views import APIView

from core.permissions import (
    acts_as_admin,
    IsActiveUser,
    IsInternalUser,
    IsNotStoreManager,
    IsStoreManagerReadOnly,
    IsStrictSystemAdmin,
    CanAccessFinance,
)

from .models import CatalogueCategory, CatalogueItem
from .services import published_items, can_review_catalogue, categories_with_item_counts
from .usage import with_usage
from .availability import visible_items, manages_catalogue, categories_for, organisation_pairs
from .serializers import (
    CatalogueCategorySerializer,
    FrontendCatalogueItemSerializer,
    CatalogueItemErrorSerializer,
    CatalogueItemPageSerializer,
    CatalogueItemSerializer,
)

TRUTHY = {"1", "true", "t", "yes", "y", "on"}
FALSY = {"0", "false", "f", "no", "n", "off"}


def _parse_bool(value, default):
    if value is None:
        return default
    normalized = value.strip().lower()
    if normalized in TRUTHY:
        return True
    if normalized in FALSY:
        return False
    return default


class CataloguePagination(PageNumberPagination):
    page_size_query_param = "page_size"
    max_page_size = 1000


class CatalogueItemListView(APIView):
    """List and search the approved catalogue of goods and services."""

    permission_classes = [IsStoreManagerReadOnly]

    @extend_schema(
        tags=["CATALOGUE"],
        summary="List catalogue items",
        operation_id="catalogue_item_list",
        request=None,
        parameters=[
            OpenApiParameter(
                "search",
                str,
                description="Search item name or category.",
            ),
            OpenApiParameter(
                "type",
                str,
                description="Filter by item type: goods or services.",
            ),
            OpenApiParameter(
                "category",
                str,
                description="Filter by exact category name.",
            ),
            OpenApiParameter(
                "is_active",
                str,
                description="Filter by active status (default true, only the approved list).",
            ),
            OpenApiParameter("page", int, description="Page number."),
            OpenApiParameter(
                "page_size", int, description="Number of results per page."
            ),
        ],
        responses={200: CatalogueItemPageSerializer, 400: OpenApiTypes.OBJECT},
    )
    def get(self, request):
        items = visible_items(published_items(), request)

        search = request.query_params.get("search", "").strip()
        if search:
            items = items.filter(
                Q(name__icontains=search) | Q(category__icontains=search)
                | Q(categories__name__icontains=search, categories__is_active=True)
            )

        item_type = request.query_params.get("type", "").strip()
        if item_type:
            items = items.filter(type__iexact=item_type)

        category = request.query_params.get("category", "").strip()
        if category:
            items = items.filter(
                Q(categories__name=category, categories__is_active=True)
                | Q(categories__isnull=True, category=category)
            )

        # The catalogue is an "approved list" used to pick items, so by default
        # only active items are returned.
        is_active = _parse_bool(request.query_params.get("is_active"), default=True)
        items = items.filter(is_active=is_active).order_by("name", "pk").distinct()

        paginator = CataloguePagination()
        page = paginator.paginate_queryset(with_usage(items), request, view=self)
        return paginator.get_paginated_response(
            CatalogueItemSerializer(page, many=True, context={'request': request}).data
        )

    @extend_schema(
        tags=["CATALOGUE"],
        summary="Create a catalogue item",
        operation_id="catalogue_item_create",
        request=CatalogueItemSerializer,
        responses={201: CatalogueItemSerializer, 400: OpenApiTypes.OBJECT},
    )
    def post(self, request):
        raise ValidationError(
            {
                "detail": "Submit catalogue changes to Finance through catalogue submissions."
            }
        )


class CatalogueItemDetailView(APIView):
    permission_classes = [IsStoreManagerReadOnly]

    def get_object(self, pk):
        try:
            return with_usage(visible_items(published_items(), self.request)).get(pk=pk)
        except CatalogueItem.DoesNotExist:
            raise NotFound()

    @extend_schema(
        tags=["CATALOGUE"],
        summary="Retrieve a catalogue item",
        operation_id="catalogue_item_retrieve",
        request=None,
        responses={200: CatalogueItemSerializer, 404: CatalogueItemErrorSerializer},
    )
    def get(self, request, pk):
        item = self.get_object(pk)
        return Response(CatalogueItemSerializer(item, context={'request': request}).data, status=status.HTTP_200_OK)

    @extend_schema(
        tags=["CATALOGUE"],
        summary="Partially update a catalogue item",
        description=(
            "Update catalogue item fields. Set is_active to false to retire an "
            "item; items are never hard-deleted."
        ),
        operation_id="catalogue_item_partial_update",
        request=CatalogueItemSerializer,
        responses={
            200: CatalogueItemSerializer,
            400: OpenApiTypes.OBJECT,
            404: CatalogueItemErrorSerializer,
        },
    )
    def patch(self, request, pk):
        raise ValidationError(
            {
                "detail": "Published catalogue items cannot be changed without Finance review."
            }
        )

    def delete(self, request, pk):
        if not IsStrictSystemAdmin().has_permission(request, self):
            raise PermissionDenied("Only a system administrator can delete catalogue items.")
        from django.db import transaction
        from audit.models import AuditLog
        from audit.services import record_audit
        with transaction.atomic():
            item = published_items().select_for_update(of=("self",)).filter(pk=pk).first()
            if item is None:
                raise NotFound()
            # Keep existing request references intact while removing the item from selection.
            item.is_active = False
            item.save(update_fields=["is_active", "updated_at"])
            record_audit(action=AuditLog.Action.DELETE, module="catalogue", request=request,
                         instance=item, details=f"Catalogue item removed: {item.name}.",
                         changes={"is_active": {"from": True, "to": False}})
        return Response(status=status.HTTP_204_NO_CONTENT)


class FinancePublicationRequired:
    def post(self, request, *args, **kwargs):
        raise ValidationError(
            {
                "detail": "Submit catalogue changes to Finance through catalogue submissions."
            }
        )

    patch = post
    put = post
    delete = post


class FrontendCatalogueListView(FinancePublicationRequired, generics.ListAPIView):
    permission_classes = [IsStoreManagerReadOnly]
    serializer_class = FrontendCatalogueItemSerializer
    queryset = published_items().order_by("name", "pk")

    def get_queryset(self):
        return with_usage(visible_items(super().get_queryset(), self.request))


class FrontendCatalogueDetailView(FinancePublicationRequired, generics.RetrieveAPIView):
    permission_classes = [IsStoreManagerReadOnly]
    serializer_class = FrontendCatalogueItemSerializer
    queryset = published_items()

    def get_queryset(self):
        return with_usage(visible_items(super().get_queryset(), self.request))


class CatalogueCategoryListView(FinancePublicationRequired, generics.ListAPIView):
    permission_classes = [IsStoreManagerReadOnly]
    pagination_class = CataloguePagination
    serializer_class = CatalogueCategorySerializer
    queryset = categories_with_item_counts()

    def get_queryset(self):
        items = visible_items(published_items(), self.request)
        queryset = categories_with_item_counts(items).select_related('reviewer_category').prefetch_related('availability')
        return queryset if manages_catalogue(self.request) else queryset.filter(pk__in=categories_for(organisation_pairs(self.request.user)).values('pk'))


class CatalogueCategoryDetailView(FinancePublicationRequired, generics.RetrieveAPIView):
    permission_classes = [IsStoreManagerReadOnly]
    serializer_class = CatalogueCategorySerializer
    queryset = CatalogueCategory.objects.all()

    def get_queryset(self):
        queryset = super().get_queryset().select_related('reviewer_category').prefetch_related('availability')
        return queryset if manages_catalogue(self.request) else queryset.filter(pk__in=categories_for(organisation_pairs(self.request.user)).values('pk'))

    def delete(self, request, pk):
        from .services import delete_category
        delete_category(request, pk)
        return Response(status=status.HTTP_204_NO_CONTENT)


class CatalogueSubmissionView(APIView):
    permission_classes = [IsActiveUser, IsInternalUser, IsNotStoreManager]

    @staticmethod
    def representation(submission, user):
        from .services import is_finance

        return {
            "id": submission.pk,
            "submission_type": submission.submission_type,
            "status": submission.status,
            "rows": submission.rows,
            "source_name": submission.source_name,
            "created_at": submission.created_at,
            "submitted_by": submission.submitted_by.get_full_name()
            or submission.submitted_by.get_username(),
            "reviewed_by": (
                (
                    submission.reviewed_by.get_full_name()
                    or submission.reviewed_by.get_username()
                )
                if submission.reviewed_by
                else None
            ),
            "review_note": submission.review_note,
            "can_review": can_review_catalogue(user, submission),
            "has_file": bool(submission.source_file),
            "revision_of": submission.revision_of_id,
        }

    def get(self, request):
        from .models import CatalogueSubmission
        from .services import is_finance

        submissions = CatalogueSubmission.objects.select_related(
            "submitted_by", "reviewed_by"
        )
        if not is_finance(request.user) and not acts_as_admin(request.user):
            from .services import can_review_catalogue
            covered_ids = [item.pk for item in submissions.filter(status='Pending') if can_review_catalogue(request.user, item)]
            submissions = submissions.filter(Q(submitted_by=request.user) | Q(reviewed_by=request.user) | Q(pk__in=covered_ids))
        paginator = PageNumberPagination()
        paginator.page_size = 10
        page = paginator.paginate_queryset(submissions, request, view=self)
        return paginator.get_paginated_response(
            [self.representation(item, request.user) for item in page]
        )

    def post(self, request):
        import json
        from core.permissions import IsStrictSystemAdmin
        from rest_framework.exceptions import PermissionDenied
        from .services import extract_rows, normalize_rows, submit_catalogue, skip_saved_items

        if not IsStrictSystemAdmin().has_permission(request, self):
            raise PermissionDenied("System administrator access is required.")
        upload = request.FILES.get("file")
        rows = request.data.get("rows")
        if isinstance(rows, str):
            try:
                rows = json.loads(rows)
            except ValueError:
                raise ValidationError(
                    {"rows": "Provide a valid list of catalogue rows."}
                )
        if upload:
            upload.catalogue_update_existing = str(request.data.get('update_existing', '')).lower() == 'true'
            extracted = extract_rows(upload)
            if rows is None:
                rows = extracted
        rows = normalize_rows(
            rows,
            skip_existing=skip_saved_items(upload),
            report=getattr(upload, 'catalogue_import_report', None),
            require_routing=request.data.get("action") != "preview",
        )
        if upload and not rows:
            return Response({'rows': [], 'status': 'No new items', 'source_name': upload.name,
                'import_report': getattr(upload, 'catalogue_import_report', []) + ['No new items to send for approval.']})
        if request.data.get("action") == "preview":
            from core.record_codes import preview_record_codes

            generated = iter(preview_record_codes(
                'item', sum(bool(row['name'] and not row['code']) for row in rows),
                excluded=[row['code'] for row in rows if row['code']],
            ))
            for row in rows:
                if row['name'] and not row['code']:
                    row['code'] = next(generated)
            return Response(
                {"rows": rows, "source_name": upload.name if upload else "Manual entry",
                 "import_report": getattr(upload, "catalogue_import_report", [])}
            )
        revision_of = None
        if request.data.get('revision_of') is not None:
            from .models import CatalogueSubmission
            from django.shortcuts import get_object_or_404
            revision_id = request.data.get('revision_of')
            if not str(revision_id).isdecimal() or len(str(revision_id)) > 18:
                raise ValidationError({'revision_of': 'Invalid returned submission.'})
            revision_of = get_object_or_404(CatalogueSubmission, pk=revision_id, submitted_by=request.user, status='Returned')
        submission = submit_catalogue(request, rows, upload, revision_of=revision_of)
        if submission is None:
            return Response({'rows': [], 'status': 'No new items', 'source_name': upload.name,
                'import_report': getattr(upload, 'catalogue_import_report', []) + ['No new items to send for approval.']})
        return Response({**self.representation(submission, request.user),
            'import_report': getattr(upload, 'catalogue_import_report', [])}, status=201)


class CatalogueSuggestionView(APIView):
    """Requester endpoint for category and item proposals, separate from requisitions."""
    permission_classes = [IsActiveUser, IsInternalUser, IsNotStoreManager]
    http_method_names = ["get", "post", "options"]

    def get(self, request):
        from .models import CatalogueSubmission
        submissions = CatalogueSubmission.objects.filter(
            submitted_by=request.user,
            submission_type=CatalogueSubmission.SubmissionType.REQUESTER_SUGGESTION,
        ).select_related("submitted_by", "reviewed_by")
        paginator = PageNumberPagination()
        paginator.page_size = 10
        page = paginator.paginate_queryset(submissions, request, view=self)
        return paginator.get_paginated_response([
            CatalogueSubmissionView.representation(item, request.user)
            for item in page
        ])

    def post(self, request):
        from django.shortcuts import get_object_or_404
        from .models import CatalogueSubmission
        from .services import submit_catalogue_suggestion

        revision_id = request.data.get("revision_of")
        revision_of = None
        if revision_id not in (None, ""):
            if not str(revision_id).isdecimal() or len(str(revision_id)) > 18:
                raise ValidationError({"revision_of": "Invalid returned suggestion."})
            revision_of = get_object_or_404(
                CatalogueSubmission,
                pk=revision_id,
                submitted_by=request.user,
                submission_type=CatalogueSubmission.SubmissionType.REQUESTER_SUGGESTION,
                status="Returned",
            )
        submission = submit_catalogue_suggestion(
            request,
            request.data.get("category", ""),
            request.data.get("items"),
            revision_of,
        )
        return Response(CatalogueSubmissionView.representation(submission, request.user), status=201)


class CatalogueReviewerCategoriesView(APIView):
    """Expose only the reviewer-category choices Finance needs for catalogue routing."""
    permission_classes = [CanAccessFinance]
    http_method_names = ["get", "head", "options"]

    def get(self, request):
        from .models import ReviewerCategory
        return Response([
            {"id": category.pk, "name": category.name}
            for category in ReviewerCategory.objects.filter(
                department__is_active=True,
                department__activation_pending=False,
            ).order_by("name", "pk")
        ])


class CatalogueReviewView(CatalogueSubmissionView):
    http_method_names = ["post", "options"]

    def post(self, request, pk):
        from django.db import IntegrityError
        from django.shortcuts import get_object_or_404
        from .models import CatalogueSubmission
        from .services import review_catalogue

        get_object_or_404(CatalogueSubmission, pk=pk)
        decision = str(request.data.get("decision", ""))
        note = str(request.data.get("note", ""))
        if len(note) > 5000:
            raise ValidationError({"note": "Use at most 5,000 characters."})
        try:
            submission = review_catalogue(request, pk, decision, note, request.data.get("rows"))
        except IntegrityError as exc:
            raise ValidationError(
                {
                    "detail": "The catalogue changed while this submission was being reviewed. Refresh and review it again."
                }
            ) from exc
        return Response(self.representation(submission, request.user))


class CatalogueSourceView(CatalogueSubmissionView):
    http_method_names = ["get", "head", "options"]

    def get(self, request, pk):
        from django.http import FileResponse
        from django.shortcuts import get_object_or_404
        from rest_framework.exceptions import PermissionDenied
        from .models import CatalogueSubmission
        from .services import is_finance

        submission = get_object_or_404(CatalogueSubmission, pk=pk)
        if not (
            is_finance(request.user)
            or acts_as_admin(request.user)
            or request.user.pk == submission.submitted_by_id
            or can_review_catalogue(request.user, submission)
        ):
            raise PermissionDenied()
        if not submission.source_file:
            raise NotFound("This submission was entered manually.")
        response = FileResponse(
            submission.source_file.open("rb"),
            as_attachment=True,
            filename=submission.source_name,
        )
        response["X-Content-Type-Options"] = "nosniff"
        return response
