"""Read-only inventory of Budget Holder ownership and report scope gaps."""

from collections import defaultdict
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand
from django.db import connection, transaction
from django.db.models import Prefetch

from configuration.models import BudgetAllocation, BudgetItem
from configuration.services import organisation_date
from core.permissions import IsBudgetHolder, is_auditor
from departments.models import CostCenter
from reports.models import DEPARTMENT_REPORT_TYPES, ReportRun
from requisitions.budget_holder_scope import requests_in_holder_scope
from requisitions.models import ItemBudgetReservation, Requisition, RequisitionItem
from requisitions.services import BUDGET_HOLDER_ROLE_PATTERN
from suppliers.models import SupplierAccount


def ownership_gap(request, centres, departments, *, has_holds, has_plans):
    holds = request.item_budget_reservations.filter(submission_at=request.submitted_at).select_related(
        "budget_item__line__allocation__cost_center",
    ) if has_holds else ()
    if holds:
        candidates = {hold.budget_item.line.allocation.cost_center for hold in holds}
        if len({centre.owner_id for centre in candidates}) > 1:
            return candidates, "Current-submission reservations point to centres with different owners or an unassigned owner."
        return None

    day = organisation_date(request.submitted_at)
    items = list(request.items.all()) if has_plans else []
    plans = BudgetItem.objects.filter(
        school_id=request.school_id, line__allocation__cost_center__department_id=request.department_id,
        catalogue_item_id__in={item.catalogue_item_id for item in items},
        start_date__lte=day, end_date__gte=day,
    ).select_related("line__allocation__cost_center") if has_plans else ()
    by_item = defaultdict(set)
    for plan in plans:
        by_item[plan.catalogue_item_id].add(plan.line.allocation.cost_center)
    matched = set().union(*by_item.values())
    if len({centre.owner_id for centre in matched}) > 1:
        return matched, "Dated item plans point to centres with different owners or an unassigned owner."
    if items and all(by_item[item.catalogue_item_id] for item in items):
        return None

    allocation_ids = BudgetAllocation.objects.filter(
        cost_center__department_id=request.department_id, cost_center__is_active=True,
        financial_year__start_date__lte=day, financial_year__end_date__gte=day,
    ).values_list("cost_center_id", flat=True)
    fallback = {centres[centre_id] for centre_id in allocation_ids}
    fallback = fallback or departments[request.department_id]
    candidates = fallback | matched
    if len({centre.owner_id for centre in candidates}) > 1:
        evidence = "dated allocations" if allocation_ids else "active department centres"
        return candidates, f"No complete item-budget mapping. The {evidence} do not identify one owner."
    return None


class Command(BaseCommand):
    help = "List ambiguous legacy Budget Holder requests and stale report snapshots. Always read-only."

    def handle(self, *args, **options):
        with transaction.atomic(durable=True), connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            self.inspect_legacy(set(connection.introspection.table_names(cursor)))

    def inspect_legacy(self, tables):
        has_supplier_accounts = SupplierAccount._meta.db_table in tables
        has_holds = ItemBudgetReservation._meta.db_table in tables
        has_plans = BudgetItem._meta.db_table in tables
        self.stdout.write("DRY RUN — no database writes")
        if not (has_holds and has_plans and has_supplier_accounts):
            missing = sorted({
                model._meta.db_table for model in (ItemBudgetReservation, BudgetItem, SupplierAccount)
            } - tables)
            self.stdout.write("PRELIMINARY — local schema lacks " + ", ".join(missing))
            self.stdout.write("Results use only the ownership evidence present in this database.")

        holder_users = get_user_model().objects.filter(
            is_active=True, groups__name__iregex=BUDGET_HOLDER_ROLE_PATTERN,
        ).distinct()
        if not has_supplier_accounts:
            holder_users = holder_users.exclude(groups__name__iexact="Supplier").exclude(
                groups__name__iexact="Store Manager",
            )
        holders = {
            user.pk: user
            for user in holder_users.only("pk", "is_active", "is_staff", "is_superuser")
            if not has_supplier_accounts or IsBudgetHolder().has_permission(SimpleNamespace(user=user), None)
        }
        centres = CostCenter.objects.filter(is_active=True, department__is_active=True)
        centres = {centre.pk: centre for centre in centres}
        departments = defaultdict(set)
        owned = defaultdict(set)
        for centre in centres.values():
            departments[centre.department_id].add(centre)
            owned[centre.owner_id].add(centre.pk)

        requests = Requisition.objects.filter(
            submitted_at__isnull=False, archived_at__isnull=True, department__is_active=True,
        ).exclude(status__in=[Requisition.Status.DRAFT, Requisition.Status.RETURNED_FOR_REVISION])
        scoped_ids = set()
        if has_holds and has_plans:
            for holder_id in holders.keys() & owned.keys():
                scoped_ids.update(requests_in_holder_scope(requests, holders[holder_id]).values_list("pk", flat=True))

        self.stdout.write("Ambiguous requisitions outside every Budget Holder's budget scope")
        last_status = None
        fields = ["id", "department__name", "status", "submitted_at"]
        if has_plans:
            fields.append("school_id")
            requests = requests.prefetch_related(Prefetch(
                "items", queryset=RequisitionItem.objects.only("requisition_id", "catalogue_item_id"),
            ))
        candidates = requests.select_related("department").only(*fields).order_by("status", "pk")
        inspected = 0
        for request in candidates.iterator(chunk_size=200):
            inspected += 1
            if request.pk in scoped_ids:
                continue
            gap = ownership_gap(request, centres, departments, has_holds=has_holds, has_plans=has_plans)
            if gap is None:
                continue
            relevant_centres, reason = gap
            if request.status != last_status:
                self.stdout.write(f"  {request.status}")
                last_status = request.status
            labels = ", ".join(
                f"{centre.code} ({centre.name}, owner #{centre.owner_id})"
                if centre.owner_id else f"{centre.code} ({centre.name}, unassigned)"
                for centre in sorted(relevant_centres, key=lambda centre: centre.code)
            )
            self.stdout.write(f"    #{request.pk} | {request.department.name} | {labels} | {reason}")
        if last_status is None:
            self.stdout.write("  None")

        self.stdout.write(f"  Requisitions inspected: {inspected}")

        self.stdout.write("Budget Holder report snapshots to regenerate")
        report_holders = {
            user.pk for user in holders.values()
            if not (user.is_staff or user.is_superuser or is_auditor(user))
        }
        snapshots = ReportRun.objects.filter(
            generated_by_id__in=report_holders, report_type__in=DEPARTMENT_REPORT_TYPES,
        ).values_list("pk", "report_type", "generated_by_id", "filters").order_by("pk")
        count = inspected = 0
        for pk, report_type, owner_id, filters in snapshots.iterator():
            inspected += 1
            scope = filters.get("budget_cost_centres")
            if filters.get("budget_holder") != owner_id or not isinstance(scope, list):
                reason = "Legacy snapshot has no recorded Budget Holder scope."
            elif any(not isinstance(centre_id, int) or centre_id not in owned[owner_id] for centre_id in scope):
                reason = "At least one centre recorded on the snapshot is no longer assigned and active."
            else:
                continue
            department = filters.get("department_name") or filters.get("department") or "unknown"
            self.stdout.write(f"  #{pk} | {report_type} | creator #{owner_id} | {department} | {reason}")
            count += 1
        if not count:
            self.stdout.write("  None")
        self.stdout.write(f"  Budget Holder report snapshots inspected: {inspected}")
