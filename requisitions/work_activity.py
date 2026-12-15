"""Read-only attribution for requests already authorized by their calling view.

Only safe action labels, identities and timestamps leave this module. Audit
payloads, private comments, IP addresses and committee ballots are not exposed.
Queries are batched across a serializer page, never one query per request.
"""
from collections import defaultdict

from django.apps import apps
from django.db.models import Q
from rest_framework import serializers

from audit.models import AuditLog


LINKS = (
    ("requisitions.Solicitation", "requisition_id", "Sourcing document"),
    ("requisitions.SingleSourcePurchase", "requisition_id", "Single-source decision"),
    ("requisitions.PurchaseOrder", "requisition_id", "Purchase order"),
    ("requisitions.RequisitionPayment", "requisition_id", "Payment"),
    ("requisitions.FinanceBudgetValidation", "requisition_id", "Budget validation"),
    ("requisitions.BidEvaluation", "requisition_id", "Bid evaluation"),
    ("deliveries.Delivery", "requisition_id", "Delivery"),
    ("contracts.Contract", "requisition_id", "Contract"),
    ("invoices.SupplierInvoice", "requisition_id", "Invoice"),
    ("stores.GoodsReceipt", "purchase_order__requisition_id", "Goods receipt"),
    ("stores.StockIssue", "requisition_id", "Stock issue"),
    ("requisitions.PurchaseOrderDeliveryUpdate", "purchase_order__requisition_id", "Delivery update"),
    ("contracts.ContractChange", "contract__requisition_id", "Contract change"),
    ("contracts.ServiceEvidence", "contract__requisition_id", "Service evidence"),
)
ACTION_LABELS = {"create": "Created", "update": "Updated", "delete": "Deleted",
                 "approve": "Approved", "reject": "Rejected", "return": "Returned",
                 "configure": "Configured", "other": "Action recorded"}


def person_name(user, snapshot=""):
    return (user.get_full_name().strip() or user.get_username()) if user else (snapshot or "Person not recorded")


def audit_event(audit, subject):
    # Recognize fixed application messages, never echo free-text audit details.
    action = {
        "Sourcing document draft saved.": "Draft saved",
        "Sourcing document published to selected suppliers.": "Published",
        "Purchase Order dispatch requested.": "Dispatch requested",
    }.get(audit.details, ACTION_LABELS[audit.action])
    return {"id": f"audit-{audit.pk}", "actor_id": audit.actor_id,
            "actor_name": person_name(audit.actor, audit.actor_name_snapshot),
            "action": action, "subject": subject, "timestamp": audit.created_at.isoformat()}


def activity_for_requests(request_ids):
    """Return attribution only for the supplied, already-visible request IDs."""
    ids = set(request_ids)
    result = {pk: [] for pk in ids}
    if not ids:
        return result
    targets = defaultdict(set)
    labels = {"requisitions.Requisition": "Request"}
    for pk in ids:
        targets[("requisitions.Requisition", str(pk))].add(pk)
    for model_label, path, label in LINKS:
        labels[model_label] = label
        for pk, request_id in apps.get_model(model_label).objects.filter(
            **{f"{path}__in": ids}
        ).values_list("pk", path):
            targets[(model_label, str(pk))].add(request_id)
    # A single sourcing document can serve several requests (lots).
    for document_id, request_id in apps.get_model("requisitions.SolicitationRequisition").objects.filter(
        requisition_id__in=ids
    ).values_list("solicitation_id", "requisition_id"):
        targets[("requisitions.Solicitation", str(document_id))].add(request_id)
    by_type = defaultdict(list)
    for model_label, object_id in targets:
        by_type[model_label].append(object_id)
    scope = Q(pk__in=[])
    for model_label, object_ids in by_type.items():
        scope |= Q(object_type=model_label, object_id__in=object_ids)
    audits = AuditLog.objects.filter(scope, status="success", action__in=ACTION_LABELS).select_related("actor")
    for audit in audits:
        event = audit_event(audit, labels[audit.object_type])
        for pk in targets[(audit.object_type, audit.object_id)]:
            result[pk].append(event)
    # Catalogue decisions are an independent immutable event stream.
    decisions = apps.get_model("requisitions.CatalogueWorkflowDecision").objects.filter(
        requisition_id__in=ids
    ).select_related("actor")
    for decision in decisions:
        result[decision.requisition_id].append({
            "id": f"catalogue-{decision.pk}", "actor_id": decision.actor_id,
            "actor_name": person_name(decision.actor),
            "action": ACTION_LABELS.get(decision.action.lower(), decision.action.replace("_", " ").capitalize()),
            "subject": "Catalogue workflow", "timestamp": decision.created_at.isoformat(),
        })
    # Preserve attribution for legacy reviews that predate the audit trail.
    for review in apps.get_model("requisitions.RequisitionReview").objects.filter(
        requisition_id__in=ids
    ).select_related("reviewer", "level"):
        action = "Approved" if review.decision == "approved" else "Rejected"
        events = result[review.requisition_id]
        if any(e["actor_id"] == review.reviewer_id and e["action"] == action
               and e["timestamp"][:19] == review.created_at.isoformat()[:19] for e in events):
            continue
        events.append({"id": f"review-{review.pk}", "actor_id": review.reviewer_id,
                       "actor_name": person_name(review.reviewer), "action": action,
                       "subject": review.level.name if review.level else "Request review",
                       "timestamp": review.created_at.isoformat()})
    return {pk: sorted(events, key=lambda e: (e["timestamp"], e["id"]), reverse=True)
            for pk, events in result.items()}


class WorkActivityListSerializer(serializers.ListSerializer):
    def to_representation(self, data):
        rows = list(data.all() if hasattr(data, "all") else data)
        self.context["work_activity"] = activity_for_requests(row.pk for row in rows)
        return super().to_representation(rows)


def serialized_activity(serializer, obj):
    cache = serializer.context.setdefault("work_activity", {})
    if obj.pk not in cache:
        cache.update(activity_for_requests([obj.pk]))
    return cache[obj.pk]


class RecordActivityMixin(serializers.Serializer):
    """Attribute only this authorized object, not its wider request, to viewers."""
    work_activity = serializers.SerializerMethodField()

    def get_work_activity(self, obj) -> list[dict]:
        label = obj._meta.label
        cache = self.context.setdefault("record_work_activity", {})
        key = (label, obj.pk)
        if key not in cache:
            root = self.root
            rows = list(root.instance) if isinstance(root, serializers.ListSerializer) and root.instance is not None else [obj]
            ids = [row.pk for row in rows if row._meta.label == label]
            cache.update({(label, pk): [] for pk in ids})
            for audit in AuditLog.objects.filter(object_type=label, object_id__in=list(map(str, ids)),
                    status="success", action__in=ACTION_LABELS).select_related('actor').order_by('-created_at', '-pk'):
                cache[(label, int(audit.object_id))].append(audit_event(audit, obj._meta.verbose_name.capitalize()))
        return cache[key]
