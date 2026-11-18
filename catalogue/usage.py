"""Demand is derived from submitted requests, never entered on the catalogue."""
from datetime import timedelta

from django.db.models import Count, IntegerField, OuterRef, Subquery, Sum, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

USAGE_DAYS = 90
HIGH_USAGE_REQUESTS = 5


def with_usage(items, *, now=None):
    from requisitions.models import RequisitionItem

    now = now or timezone.now()
    lines = RequisitionItem.objects.filter(
        catalogue_item_id=OuterRef('pk'),
        requisition__submitted_at__gte=now - timedelta(days=USAGE_DAYS),
        requisition__submitted_at__lte=now,
    ).exclude(requisition__status__in=['DRAFT', 'REJECTED']).order_by().values('catalogue_item_id')
    totals = lines.annotate(requests=Count('requisition_id', distinct=True), requested=Sum('quantity'))
    return items.annotate(
        request_count=Coalesce(Subquery(totals.values('requests')[:1], output_field=IntegerField()), Value(0)),
        requested_quantity=Coalesce(Subquery(totals.values('requested')[:1], output_field=IntegerField()), Value(0)),
    )
