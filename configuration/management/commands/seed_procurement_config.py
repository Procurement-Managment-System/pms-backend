import json

from django.core.management.base import BaseCommand
from django.db import transaction

from audit.finance import DEFAULT_FINANCE_AUDIT_PAIRS, FINANCE_AUDIT_SETTING
from approvals.models import (
    ApprovalLevel,
    ApprovalRule,
    ProcurementMethod,
)
from configuration.models import (
    EscalationRule,
    FinancialPeriod,
    ProcurementRule,
    SystemSetting,
    WorkflowRoute,
    WorkflowRouteStage,
)
from invoices.services import DEFAULT_TOLERANCE, TOLERANCE_SETTING
from notifications.models import (
    NotificationEvent,
    NotificationRule,
    NotificationTemplate,
)

SETTINGS = [
    ("procurement.currency", "Default Currency", "UGX", "string", "procurement"),
    ("procurement.fiscal_year_start", "Fiscal Year Start (MM-DD)", "07-01", "string", "finance"),
    ("procurement.budget_validation_required", "Require Budget Validation", "true", "boolean", "procurement"),
    ("procurement.rfq_min_suppliers", "Minimum Suppliers per RFQ", "3", "integer", "procurement"),
    ("stores.vendor_score.weight.delivery_timeliness", "Vendor score delivery timeliness weight", "1", "decimal", "procurement"),
    ("stores.vendor_score.weight.quality", "Vendor score quality weight", "1", "decimal", "procurement"),
    ("stores.vendor_score.weight.quantity_accuracy", "Vendor score quantity accuracy weight", "1", "decimal", "procurement"),
    ("stores.vendor_score.weight.documentation", "Vendor score documentation weight", "1", "decimal", "procurement"),
    ("approvals.reminder_days", "Approval Reminder (days)", "2", "integer", "approvals"),
    ("approvals.default_sla_hours", "Default Approval SLA (hours)", "48", "integer", "approvals"),
    ("notifications.email_enabled", "Enable Email Notifications", "true", "boolean", "notifications"),
    ("notifications.sms_enabled", "Enable SMS Notifications", "false", "boolean", "notifications"),
    ("budget.alert_high_usage_percent", "High budget usage threshold (%)", "50", "decimal", "notifications"),
    ("budget.alert_repeat_days", "Budget alert repeat interval (days)", "1", "integer", "notifications"),
    ("security.session_timeout_minutes", "Session Timeout (minutes)", "30", "integer", "security"),
    ("security.mfa_enabled", "Enable MFA (optional)", "false", "boolean", "security"),
    ("security.password_min_length", "Password Minimum Length", "8", "integer", "security"),
]

INVOICE_SETTINGS = (
    (TOLERANCE_SETTING, "Invoice match tolerance percent", str(DEFAULT_TOLERANCE), SystemSetting.ValueType.DECIMAL),
    ("invoices.enforce_separation_of_duties", "Require an independent invoice verifier", "true", SystemSetting.ValueType.BOOLEAN),
    ("payments.require_verified_invoice", "Require verified invoices for payment confirmation", "false", SystemSetting.ValueType.BOOLEAN),
)

APPROVAL_LEVELS = [
    ("Reviewer", 1, "Reviewer"),
    ("Approver", 2, "Approver"),
    ("Finance", 3, "Finance"),
    ("Procurement", 4, "Procurement Officer"),
    ("Evaluation Committee", 5, "Evaluation Committee"),
    ("Procurement Manager", 6, "Procurement Manager"),
]

PROCUREMENT_RULES = [
    {
        "code": "MICRO",
        "name": "Micro Purchase",
        "procurement_method": ProcurementMethod.DIRECT,
        "min_amount": "0.00",
        "max_amount": "1000000.00",
        "requires_rfq": False,
        "requires_board_approval": False,
    },
    {
        "code": "RFQ",
        "name": "Request for Quotation",
        "procurement_method": ProcurementMethod.RFQ,
        "min_amount": "1000000.00",
        "max_amount": "10000000.00",
        "requires_rfq": True,
        "requires_board_approval": False,
    },
    {
        "code": "TENDER",
        "name": "Open Tender",
        "procurement_method": ProcurementMethod.OPEN_TENDER,
        "min_amount": "10000000.00",
        "max_amount": "100000000.00",
        "requires_rfq": True,
        "requires_board_approval": False,
    },
    {
        "code": "BOARD",
        "name": "Board Approval Threshold",
        "procurement_method": ProcurementMethod.OPEN_TENDER,
        "min_amount": "100000000.00",
        "max_amount": None,
        "requires_rfq": True,
        "requires_board_approval": True,
    },
]

# name -> list of (stage name, approval level name, is_parallel)
WORKFLOW_ROUTES = [
    {
        "code": "GOODS",
        "name": "Goods Requisition",
        "requisition_type": "goods",
        "is_emergency_path": False,
        "stages": [
            ("Reviewer Review", "Reviewer", False),
            ("Approver Review", "Approver", False),
            ("Finance Validation", "Finance", False),
            ("Procurement Processing", "Procurement", False),
        ],
    },
    {
        "code": "SERVICES",
        "name": "Services Requisition",
        "requisition_type": "services",
        "is_emergency_path": False,
        "stages": [
            ("Reviewer Review", "Reviewer", False),
            ("Approver Review", "Approver", False),
            ("Finance Validation", "Finance", False),
            ("Evaluation Committee", "Evaluation Committee", False),
            ("Procurement Manager Approval", "Procurement Manager", False),
        ],
    },
    {
        "code": "EMERGENCY",
        "name": "Emergency Requisition",
        "requisition_type": "any",
        "is_emergency_path": True,
        "stages": [
            ("Reviewer Review", "Reviewer", False),
            ("Approver Review", "Approver", False),
            ("Finance Validation", "Finance", False),
            ("Procurement Manager Approval", "Procurement Manager", False),
        ],
    },
]

ESCALATIONS = [
    ("Approver SLA", "Approver", 48, "Finance"),
    ("Finance SLA", "Finance", 72, "Procurement Manager"),
]

NOTIFICATION_TEMPLATES = [
    {
        "event": NotificationEvent.APPROVAL_REQUEST,
        "name": "Approval Request",
        "subject": "Action required: {title}",
        "body": "A procurement item '{title}' is awaiting your approval.",
    },
    {
        "event": NotificationEvent.PROCUREMENT_CONFIG_CHANGED,
        "name": "Procurement Configuration Changed",
        "subject": "Procurement configuration updated",
        "body": "{message}",
    },
    {
        "event": NotificationEvent.CONTRACT_EXPIRY,
        "name": "Contract Expiry",
        "subject": "Contract expiring: {title}",
        "body": "Contract '{title}' is due to expire on {expiry_date}.",
    },
]


class Command(BaseCommand):
    help = "Seed default procurement configuration (idempotent)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--only-missing",
            action="store_true",
            help="Create missing rows only. Existing rows are never changed.",
        )

    def _write(self, model, **kwargs):
        """Create or refresh a seed row; with --only-missing, never change existing rows."""
        if self.only_missing:
            return model.objects.get_or_create(**kwargs)
        return model.objects.update_or_create(**kwargs)

    @transaction.atomic
    def handle(self, *args, **options):
        self.only_missing = options.get("only_missing", False)
        self._seed_settings()
        self._seed_financial_periods()
        levels = self._seed_approval_levels()
        self._seed_procurement_rules(levels)
        self._seed_workflow_routes(levels)
        self._seed_escalations(levels)
        self._seed_notifications()
        self.stdout.write(self.style.SUCCESS("Procurement configuration seeded."))

    def _seed_settings(self):
        for key, label, value, value_type, group in SETTINGS:
            self._write(SystemSetting,
                key=key,
                defaults={
                    "label": label,
                    "value": value,
                    "value_type": value_type,
                    "group": group,
                },
            )
        SystemSetting.objects.get_or_create(
            key=FINANCE_AUDIT_SETTING,
            defaults={
                "label": "Finance audit event allowlist",
                "value": json.dumps(DEFAULT_FINANCE_AUDIT_PAIRS),
                "value_type": SystemSetting.ValueType.JSON,
                "group": SystemSetting.Group.FINANCE,
                "description": "JSON array of [module, action] pairs for the Finance audit trail.",
            },
        )
        for key, label, value, value_type in INVOICE_SETTINGS:
            SystemSetting.objects.get_or_create(
                key=key,
                defaults={
                    "label": label, "value": value, "value_type": value_type,
                    "group": SystemSetting.Group.FINANCE,
                },
            )
        self.stdout.write(f"  settings: {len(SETTINGS) + len(INVOICE_SETTINGS) + 1}")

    def _seed_financial_periods(self):
        years = [
            {
                "code": "FY-2026",
                "name": "Financial year 2026",
                "kind": FinancialPeriod.Kind.FINANCIAL_YEAR,
                "start_date": "2026-01-01",
                "end_date": "2026-12-31",
            },
            {
                "code": "FY-2027",
                "name": "Financial year 2027",
                "kind": FinancialPeriod.Kind.FINANCIAL_YEAR,
                "start_date": "2027-01-01",
                "end_date": "2027-12-31",
            },
        ]
        for item in years:
            self._write(FinancialPeriod,
                code=item["code"],
                defaults={
                    "name": item["name"],
                    "kind": item["kind"],
                    "start_date": item["start_date"],
                    "end_date": item["end_date"],
                    "is_closed": False,
                    "parent": None,
                },
            )

        fy_2026 = FinancialPeriod.objects.get(code="FY-2026")
        terms = [
            {"code": "TERM-1-FY-2026", "name": "Term 1", "start_date": "2026-01-01", "end_date": "2026-04-30"},
            {"code": "TERM-2-FY-2026", "name": "Term 2", "start_date": "2026-05-01", "end_date": "2026-08-31"},
            {"code": "TERM-3-FY-2026", "name": "Term 3", "start_date": "2026-09-01", "end_date": "2026-12-31"},
        ]
        for term in terms:
            self._write(FinancialPeriod,
                code=term["code"],
                defaults={
                    "name": term["name"],
                    "kind": FinancialPeriod.Kind.BUDGET_PERIOD,
                    "parent": fy_2026,
                    "start_date": term["start_date"],
                    "end_date": term["end_date"],
                    "is_closed": False,
                },
            )
        self.stdout.write(f"  financial periods: {FinancialPeriod.objects.count()}")

    def _seed_approval_levels(self):
        levels = {}
        for name, order, role in APPROVAL_LEVELS:
            level, _ = self._write(ApprovalLevel,
                order=order,
                role=role,
                defaults={"name": name, "is_active": True},
            )
            levels[name] = level
        self.stdout.write(f"  approval levels: {len(levels)}")
        return levels

    def _seed_procurement_rules(self, levels):
        for rule in PROCUREMENT_RULES:
            self._write(ProcurementRule,
                code=rule["code"],
                defaults={
                    "name": rule["name"],
                    "procurement_method": rule["procurement_method"],
                    "min_amount": rule["min_amount"],
                    "max_amount": rule["max_amount"],
                    "requires_rfq": rule["requires_rfq"],
                    "requires_board_approval": rule["requires_board_approval"],
                },
            )
        # Approval matrix rows for the three main levels.
        matrix = [
            ("Up to Micro Threshold", "Approver", "0.00", "1000000.00"),
            ("Finance Approval", "Finance", "1000000.00", "10000000.00"),
            ("Procurement Manager Approval", "Procurement Manager", "10000000.00", None),
        ]
        for name, level_name, min_amount, max_amount in matrix:
            self._write(ApprovalRule,
                name=name,
                defaults={
                    "level": levels.get(level_name),
                    "min_amount": min_amount,
                    "max_amount": max_amount,
                    "is_active": True,
                },
            )
        self.stdout.write(f"  procurement rules: {len(PROCUREMENT_RULES)}")

    def _seed_workflow_routes(self, levels):
        for route_data in WORKFLOW_ROUTES:
            route, _ = self._write(WorkflowRoute,
                code=route_data["code"],
                defaults={
                    "name": route_data["name"],
                    "requisition_type": route_data["requisition_type"],
                    "is_emergency_path": route_data["is_emergency_path"],
                },
            )
            for index, (stage_name, level_name, is_parallel) in enumerate(
                route_data["stages"], start=1
            ):
                self._write(WorkflowRouteStage,
                    route=route,
                    order=index,
                    defaults={
                        "name": stage_name,
                        "approval_level": levels.get(level_name),
                        "is_parallel": is_parallel,
                    },
                )
        self.stdout.write(f"  workflow routes: {len(WORKFLOW_ROUTES)}")

    def _seed_escalations(self, levels):
        for name, level_name, hours, escalate_to in ESCALATIONS:
            self._write(EscalationRule,
                name=name,
                defaults={
                    "approval_level": levels.get(level_name),
                    "escalate_after_hours": hours,
                    "escalate_to_role": escalate_to,
                },
            )
        self.stdout.write(f"  escalation rules: {len(ESCALATIONS)}")

    def _seed_notifications(self):
        for item in NOTIFICATION_TEMPLATES:
            template, _ = self._write(NotificationTemplate,
                name=item["name"],
                defaults={
                    "event": item["event"],
                    "subject_template": item["subject"],
                    "body_template": item["body"],
                },
            )
            self._write(NotificationRule,
                event=item["event"],
                name=item["name"],
                defaults={"template": template, "is_active": True},
            )
        self.stdout.write(f"  notification templates: {len(NOTIFICATION_TEMPLATES)}")
