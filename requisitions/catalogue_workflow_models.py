from django.conf import settings
from django.db import models
from django.db.models import Q


class OrganisationBudget(models.Model):
    school = models.ForeignKey("departments.School", null=True, blank=True, on_delete=models.PROTECT)
    shop = models.ForeignKey("departments.Shop", null=True, blank=True, on_delete=models.PROTECT)
    financial_year = models.ForeignKey("configuration.FinancialYear", on_delete=models.PROTECT)
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    approved = models.BooleanField(default=False)
    pending_amount = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    pending_prices = models.JSONField(default=list, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="+")

    class Meta:
        constraints = [
            models.CheckConstraint(condition=(Q(school__isnull=False, shop__isnull=True) | Q(school__isnull=True, shop__isnull=False)), name="organisation_budget_one_destination"),
            models.CheckConstraint(condition=Q(amount__gte=0), name="organisation_budget_nonnegative"),
            models.UniqueConstraint(fields=["school", "financial_year"], condition=Q(school__isnull=False), name="one_school_budget_per_year"),
            models.UniqueConstraint(fields=["shop", "financial_year"], condition=Q(shop__isnull=False), name="one_shop_budget_per_year"),
        ]


class OrganisationBudgetPrice(models.Model):
    """Optional estimating prices; these do not divide the organisation budget."""
    budget = models.ForeignKey(OrganisationBudget, on_delete=models.CASCADE, related_name="prices")
    catalogue_item = models.ForeignKey("catalogue.CatalogueItem", on_delete=models.PROTECT)
    unit_cost = models.DecimalField(max_digits=14, decimal_places=2)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["budget", "catalogue_item"], name="unique_organisation_estimate"),
            models.CheckConstraint(condition=Q(unit_cost__gt=0), name="organisation_estimate_positive"),
        ]


class CatalogueApprovalGroup(models.Model):
    requisition = models.ForeignKey("requisitions.Requisition", on_delete=models.PROTECT, related_name="approval_groups")
    procurement_class = models.CharField(max_length=24)
    revision = models.PositiveIntegerField(default=1)
    status = models.CharField(max_length=16, default="REVIEW")
    # Empty when the school/shop had no approved budget: the request went
    # ahead without a budget check or reservation.
    budget = models.ForeignKey(OrganisationBudget, null=True, blank=True, on_delete=models.PROTECT)
    reserved_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    # Set to whoever decided the group. Any approver linked to the school or
    # shop may decide (see ``catalogue_workflow.group_approvers``).
    approver = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="catalogue_approval_groups")
    # The approver who claimed the decision; only they may decide while eligible.
    claimed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="catalogue_approval_claims")
    claimed_at = models.DateTimeField(null=True, blank=True)
    reason = models.TextField(blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["requisition", "procurement_class"], name="unique_request_class_group"),
            models.CheckConstraint(condition=Q(reserved_amount__gte=0), name="catalogue_group_reservation_nonnegative"),
        ]


class CatalogueReviewTask(models.Model):
    group = models.ForeignKey(CatalogueApprovalGroup, on_delete=models.PROTECT, related_name="review_tasks")
    # Both empty on a general review: items without a reviewer category,
    # reviewed by any reviewer whose schools/shops cover the request.
    reviewer_category = models.ForeignKey("catalogue.ReviewerCategory", null=True, blank=True, on_delete=models.PROTECT)
    department = models.ForeignKey("departments.Department", null=True, blank=True, on_delete=models.PROTECT)
    revision = models.PositiveIntegerField(default=1)
    status = models.CharField(max_length=16, default="OPEN")
    claimed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="catalogue_review_claims")
    claimed_at = models.DateTimeField(null=True, blank=True)
    reason = models.TextField(blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["group", "reviewer_category"], name="unique_group_category_review")]


class CatalogueEscalation(models.Model):
    requisition = models.ForeignKey("requisitions.Requisition", on_delete=models.PROTECT, related_name="catalogue_escalations")
    revision = models.PositiveIntegerField()
    level = models.ForeignKey("approvals.ApprovalLevel", on_delete=models.PROTECT)
    required_approvals = models.PositiveIntegerField(default=1)
    status = models.CharField(max_length=16, default="PENDING")

    class Meta:
        constraints = [models.UniqueConstraint(fields=["requisition", "revision", "level"], name="unique_catalogue_escalation_round")]


class CatalogueWorkflowDecision(models.Model):
    requisition = models.ForeignKey("requisitions.Requisition", on_delete=models.PROTECT, related_name="catalogue_decisions")
    group = models.ForeignKey(CatalogueApprovalGroup, null=True, blank=True, on_delete=models.PROTECT)
    task = models.ForeignKey(CatalogueReviewTask, null=True, blank=True, on_delete=models.PROTECT)
    escalation = models.ForeignKey(CatalogueEscalation, null=True, blank=True, on_delete=models.PROTECT)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    revision = models.PositiveIntegerField()
    action = models.CharField(max_length=24)
    reason = models.TextField(blank=True)
    details = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
