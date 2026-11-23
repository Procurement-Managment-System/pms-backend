"""Safely remove obsolete approval tail stages from an existing route."""
from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from audit.models import AuditLog
from audit.services import record_audit
from core.permissions import IsStrictSystemAdmin
from notifications.services import resolve_approval_notifications
from requisitions.models import Requisition, RequisitionReview
from requisitions.services import finance_budget_validated
from .models import WorkflowRoute


class RouteHandoffCorrectionView(APIView):
    permission_classes = [IsStrictSystemAdmin]

    @transaction.atomic
    def post(self, request, pk):
        route = get_object_or_404(WorkflowRoute.objects.select_for_update(), pk=pk)
        stages = list(route.stages.select_related('approval_level').order_by('order', 'pk'))
        ids = request.data.get('remove_stage_ids')
        if not isinstance(ids, list) or len(ids) != 2 or len(set(map(str, ids))) != 2:
            raise ValidationError({'remove_stage_ids': 'Provide the two trailing stage IDs.'})
        if len(stages) < 3 or {str(s.pk) for s in stages[-2:]} != set(map(str, ids)):
            raise ValidationError({'remove_stage_ids': 'Only the final two stages may be removed.'})
        if not route.is_active or any(s.approval_level is None or not s.approval_level.is_active for s in stages):
            raise ValidationError({'route': 'All stages must have active approval levels.'})
        roles = [s.approval_level.role.strip().lower() for s in stages[-2:]]
        if roles[0] not in {'procurement', 'procurement officer'} or roles[1] not in {'cfo', 'chief financial officer'}:
            raise ValidationError({'remove_stage_ids': 'The trailing stages must be Procurement Officer followed by CFO.'})
        if route.is_exception_path or route.is_emergency_path:
            raise ValidationError({'route': 'This correction applies only to a standard route.'})
        remaining = stages[:-2]
        levels = [s.approval_level_id for s in remaining]
        roles_before = [s.approval_level.role.strip().lower() for s in remaining]
        if ('budget holder' not in roles_before or not any(r in {'finance', 'finance officer'} for r in roles_before)):
            raise ValidationError({'route': 'The remaining route must include Budget Holder and Finance.'})
        affected = list(Requisition.objects.select_for_update().filter(workflow_route=route, status=Requisition.Status.SUBMITTED, current_level_id__in=[s.approval_level_id for s in stages[-2:]]))
        for req in affected:
            approved = set(req.reviews.filter(created_at__gte=req.submitted_at, decision=RequisitionReview.Decision.APPROVED).values_list('level_id', flat=True)) if req.submitted_at else set()
            if not set(levels).issubset(approved) or not finance_budget_validated(req) or req.budget_exception_requested_at or req.exception_authorized_at:
                raise ValidationError({'requisition': f'Request {req.pk} needs manual review; its approvals and reservation cannot be verified.'})
        removed = [{'id': s.pk, 'level': s.approval_level_id, 'name': s.name} for s in stages[-2:]]
        for req in affected:
            previous_level = req.current_level_id
            req.status = Requisition.Status.APPROVED
            req.current_level = None
            req.save(update_fields=['status', 'current_level', 'updated_at'])
            resolve_approval_notifications(req)
            record_audit(action=AuditLog.Action.CONFIGURE, module='requisitions', request=request, instance=req,
                         details='Completed requisition after removing obsolete final approval stages; previous decisions and reservation retained.',
                         changes={'status': {'from': 'SUBMITTED', 'to': 'APPROVED'}, 'current_level': {'from': previous_level, 'to': None}})
        for stage in stages[-2:]:
            stage.delete()
        record_audit(action=AuditLog.Action.CONFIGURE, module='configuration', request=request, instance=route,
                     details='Removed obsolete requisition approval tail stages; completed previously approved requests.',
                     changes={'removed_stages': removed, 'released_requisitions': [req.pk for req in affected]})
        return Response({'released_requisitions': [req.pk for req in affected], 'removed_stages': removed})
