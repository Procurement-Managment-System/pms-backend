import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone
from django.db.models.functions import Lower
from django.db.models import Q


class EvaluationCommitteeMember(models.Model):
    """An evaluation committee member who evaluates suppliers.

    Members may not have a full system account; access is granted through
    secure, single-use access tokens instead.
    """

    email = models.EmailField(unique=True, db_index=True)
    full_name = models.CharField(max_length=255)
    phone = models.CharField(max_length=40, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["email", "pk"]
        constraints = [
            models.UniqueConstraint(
                Lower("email"), name="evaluation_committee_member_email_ci_uniq"
            )
        ]

    def __str__(self):
        return self.full_name or self.email


class SupplierEvaluation(models.Model):
    """A committee member's evaluation of a supplier.

    Records the evaluation criteria, score, and award recommendation so
    that supplier selection remains compliant and auditable.
    """

    class Recommendation(models.TextChoices):
        AWARD = "award", "Award"
        REJECT = "reject", "Reject"
        REBID = "rebid", "Rebid"

    committee_member = models.ForeignKey(
        EvaluationCommitteeMember,
        on_delete=models.PROTECT,
        related_name="supplier_evaluations",
    )
    supplier = models.ForeignKey(
        "suppliers.Supplier",
        on_delete=models.CASCADE,
        related_name="supplier_evaluations",
    )
    evaluation_date = models.DateTimeField(auto_now_add=True)
    criteria = models.TextField(
        help_text="Evaluation criteria used (e.g. price, technical, delivery)."
    )
    score = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        help_text="Overall weighted score out of 100.",
    )
    recommendation = models.CharField(
        max_length=10, choices=Recommendation.choices
    )
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-evaluation_date", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["committee_member", "supplier"],
                name="supplier_evaluation_member_supplier_uniq",
            ),
            models.CheckConstraint(
                condition=Q(score__gte=0) & Q(score__lte=100),
                name="supplier_evaluation_score_range",
            ),
        ]

    def calculate_weighted_score(self):
        """Calculate the overall weighted score from technical and commercial submissions."""
        from django.db.models import F, DecimalField, Sum
        from django.db.models.functions import Coalesce

        tech_scores = self.technical_scores.aggregate(
            total=Coalesce(Sum(F("technical_score") * F("weight") / 100), 0),
        )
        comm_scores = self.commercial_scores.aggregate(
            total=Coalesce(Sum(F("commercial_score") * F("weight") / 100), 0),
        )
        total = (tech_scores["total"] or 0) + (comm_scores["total"] or 0)
        return round(total, 2)

    def save(self, *args, **kwargs):
        """Override save to calculate weighted score automatically."""
        self.score = self.calculate_weighted_score()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Evaluation {self.pk} for {self.supplier.name} by {self.committee_member.email}"


class EvaluationAccessToken(models.Model):
    """A secure, time-limited access token for a committee member.

    Allows a committee member to view and submit evaluations without a
    full system account.
    """

    committee_member = models.ForeignKey(
        EvaluationCommitteeMember,
        on_delete=models.CASCADE,
        related_name="access_tokens",
        null=True,
        blank=True,
    )
    token = models.UUIDField(default=uuid.uuid4, unique=True, db_index=True, null=True, blank=True)
    assignment = models.ForeignKey(
        "CommitteeAssignment", null=True, blank=True, on_delete=models.CASCADE,
        related_name="access_tokens",
    )
    token_hash = models.CharField(max_length=64, unique=True, null=True, blank=True, db_index=True)
    expires_at = models.DateTimeField()
    is_used = models.BooleanField(default=False)
    revoked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"Token for {self.committee_member.email if self.committee_member_id else self.assignment.member.email}"

    @property
    def is_expired(self):
        from django.utils import timezone

        return timezone.now() > self.expires_at

    @property
    def is_valid(self):
        return not self.is_used and not self.is_expired and self.committee_member.is_active


class EvaluationCommittee(models.Model):
    solicitation = models.OneToOneField(
        "requisitions.Solicitation", on_delete=models.CASCADE, related_name="evaluation_committee"
    )
    technical_weight = models.DecimalField(max_digits=5, decimal_places=2, default=50)
    commercial_weight = models.DecimalField(max_digits=5, decimal_places=2, default=50)
    deadline = models.DateTimeField(null=True, blank=True)
    minimum_members = models.PositiveSmallIntegerField(default=3)
    criteria_locked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.CheckConstraint(
            condition=Q(technical_weight__gte=0) & Q(commercial_weight__gte=0)
            & Q(technical_weight__lte=100) & Q(commercial_weight__lte=100),
            name="eval_committee_section_weights_range",
        )]


class EvaluationCriterion(models.Model):
    class Section(models.TextChoices):
        TECHNICAL = "technical", "Technical"
        COMMERCIAL = "commercial", "Commercial"

    committee = models.ForeignKey(EvaluationCommittee, on_delete=models.CASCADE, related_name="criteria")
    section = models.CharField(max_length=16, choices=Section.choices)
    name = models.CharField(max_length=255)
    weight = models.DecimalField(max_digits=5, decimal_places=2)
    guidance = models.TextField(blank=True)
    order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["section", "order", "pk"]


class CommitteeAssignment(models.Model):
    class Status(models.TextChoices):
        INVITED = "INVITED", "Invited"
        OPENED = "OPENED", "Opened"
        IN_PROGRESS = "IN_PROGRESS", "In progress"
        SUBMITTED = "SUBMITTED", "Submitted"
        RECUSED = "RECUSED", "Recused"
        REVOKED = "REVOKED", "Revoked"
        EXPIRED = "EXPIRED", "Expired"

    class DeliveryStatus(models.TextChoices):
        SENT = "SENT", "Sent"
        FAILED = "FAILED", "Failed"

    committee = models.ForeignKey(EvaluationCommittee, on_delete=models.CASCADE, related_name="assignments")
    member = models.ForeignKey(EvaluationCommitteeMember, on_delete=models.PROTECT, related_name="committee_assignments")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.INVITED)
    invited_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    invited_at = models.DateTimeField(auto_now_add=True)
    last_sent_at = models.DateTimeField(null=True, blank=True)
    link_expires_at = models.DateTimeField()
    delivery_status = models.CharField(max_length=8, choices=DeliveryStatus.choices, default=DeliveryStatus.SENT)
    last_error = models.CharField(max_length=255, blank=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    reminder_sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["committee", "member"], name="committee_assignment_unique")]


class CommitteeDeclaration(models.Model):
    assignment = models.OneToOneField(CommitteeAssignment, on_delete=models.CASCADE, related_name="declaration")
    status = models.CharField(max_length=16, choices=[("none", "No conflict"), ("recused", "Recused")], default="none")
    details = models.TextField(blank=True)
    declared_at = models.DateTimeField(null=True, blank=True)


class CommitteeScore(models.Model):
    assignment = models.ForeignKey(CommitteeAssignment, on_delete=models.CASCADE, related_name="scores")
    quote = models.ForeignKey("requisitions.SupplierQuote", on_delete=models.CASCADE, related_name="committee_scores")
    criterion = models.ForeignKey(EvaluationCriterion, on_delete=models.PROTECT, related_name="scores")
    score = models.DecimalField(max_digits=5, decimal_places=2)
    comment = models.TextField(blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["assignment", "quote", "criterion"], name="committee_score_unique"),
            models.CheckConstraint(condition=Q(score__gte=0) & Q(score__lte=100), name="committee_score_range"),
        ]


class CommitteeMemberRecommendation(models.Model):
    class Decision(models.TextChoices):
        AWARD = "award", "Award"
        REJECT = "reject", "Reject"
        REBID = "rebid", "Rebid"

    assignment = models.OneToOneField(CommitteeAssignment, on_delete=models.CASCADE, related_name="recommendation")
    decision = models.CharField(max_length=8, choices=Decision.choices)
    quote = models.ForeignKey("requisitions.SupplierQuote", null=True, blank=True, on_delete=models.PROTECT)
    justification = models.TextField(blank=True)


class CommitteeRecommendation(models.Model):
    committee = models.OneToOneField(EvaluationCommittee, on_delete=models.PROTECT, related_name="recommendation")
    decision = models.CharField(max_length=8, choices=[*CommitteeMemberRecommendation.Decision.choices, ("review", "Split committee recommendation")])
    quote = models.ForeignKey("requisitions.SupplierQuote", null=True, blank=True, on_delete=models.PROTECT)
    justification = models.TextField()
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    recorded_at = models.DateTimeField(auto_now_add=True)
    bid_evaluation = models.ForeignKey("requisitions.BidEvaluation", null=True, blank=True, on_delete=models.PROTECT)


class EvaluationConflictOfInterestDeclaration(models.Model):
    """A committee member's conflict-of-interest declaration for a supplier.

    Recorded before evaluation so that supplier assessment remains
    transparent and compliant.
    """

    class Declaration(models.TextChoices):
        NONE = "none", "No conflict"
        DECLARED = "declared", "Conflict declared"
        RECUSED = "recused", "Recused from evaluation"

    committee_member = models.ForeignKey(
        EvaluationCommitteeMember,
        on_delete=models.PROTECT,
        related_name="coi_declarations",
    )
    supplier = models.ForeignKey(
        "suppliers.Supplier",
        on_delete=models.CASCADE,
        related_name="coi_declarations",
    )
    declaration = models.CharField(
        max_length=10, choices=Declaration.choices, default=Declaration.NONE
    )
    declared_at = models.DateTimeField(auto_now_add=True)
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-declared_at", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["committee_member", "supplier"],
                name="evaluation_coi_declaration_member_supplier_uniq",
            ),
        ]

    def __str__(self):
        return (
            f"COI declaration {self.declaration} for {self.supplier.name} "
            f"by {self.committee_member.email}"
        )


class TechnicalSubmissionScore(models.Model):
    """Technical submission score for supplier capability assessment."""
    
    class ScoreChoice(models.TextChoices):
        LOW = "low", "Low Capability"
        MEDIUM = "medium", "Medium Capability"
        HIGH = "high", "High Capability"
        EXCELLENT = "excellent", "Excellent Capability"
    
    committee_member = models.ForeignKey(
        EvaluationCommitteeMember,
        on_delete=models.PROTECT,
        related_name="technical_submission_scores",
    )
    supplier = models.ForeignKey(
        "suppliers.Supplier",
        on_delete=models.CASCADE,
        related_name="technical_submission_scores",
    )
    evaluation = models.ForeignKey(
        SupplierEvaluation,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="technical_scores",
    )
    technical_score = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        help_text="Technical capability score out of 100.",
    )
    weight = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=20,
        help_text="Weight of this technical score towards the overall evaluation (0-100).",
    )
    score_choice = models.CharField(
        max_length=20,
        choices=ScoreChoice.choices,
        default=ScoreChoice.MEDIUM,
    )
    criteria_assessed = models.TextField(
        blank=True,
        help_text="Technical criteria assessed.",
    )
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["committee_member", "supplier"],
                name="technical_submission_score_unique",
            ),
        ]

    def __str__(self):
        return f"Technical score {self.get_score_choice_display()} for {self.supplier.name} by {self.committee_member.email}"

class CommercialSubmissionScore(models.Model):
    """Model for commercial submission scores (EVA-004)."""
    
    class ScoreChoice(models.TextChoices):
        LOW = "low", "Low Capability"
        MEDIUM = "medium", "Medium Capability"
        HIGH = "high", "High Capability"
        EXCELLENT = "excellent", "Excellent Capability"
    
    committee_member = models.ForeignKey(
        EvaluationCommitteeMember,
        on_delete=models.PROTECT,
        related_name="commercial_submission_scores",
    )
    supplier = models.ForeignKey(
        "suppliers.Supplier",
        on_delete=models.CASCADE,
        related_name="commercial_submission_scores",
    )
    commercial_score = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        help_text="Commercial pricing score out of 100.",
    )
    weight = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=20,
        help_text="Weight of this commercial score towards the overall evaluation (0-100).",
    )
    score_choice = models.CharField(
        max_length=20,
        choices=ScoreChoice.choices,
        default=ScoreChoice.MEDIUM,
    )
    criteria_assessed = models.TextField(
        blank=True,
        help_text="Commercial criteria assessed.",
    )
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["committee_member", "supplier"],
                name="commercial_submission_score_unique",
            ),
        ]
    
    def __str__(self):
        return f"Commercial score {self.get_score_choice_display()} for {self.supplier.name} by {self.committee_member.email}"


class BoardMember(models.Model):
    """A board member who oversees procurement decisions."""
    
    class Role(models.TextChoices):
        CHAIR = "chair", "Chair"
        MEMBER = "member", "Member"
    
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="board_member",
    )
    role = models.CharField(max_length=20, choices=Role.choices, default=Role.MEMBER)
    email = models.EmailField(unique=True, db_index=True)
    phone = models.CharField(max_length=40, blank=True)
    is_active = models.BooleanField(default=True)
    appointed_at = models.DateTimeField(auto_now_add=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["role", "user__email"]
        constraints = [
            models.UniqueConstraint(
                Lower("email"), name="board_member_email_ci_uniq"
            )
        ]

    def __str__(self):
        return f"{self.get_role_display()} - {self.user.get_full_name() or self.user.username}"


class BoardMeeting(models.Model):
    """A board meeting where procurement items are reviewed."""
    
    class Status(models.TextChoices):
        SCHEDULED = "scheduled", "Scheduled"
        IN_PROGRESS = "in_progress", "In Progress"
        COMPLETED = "completed", "Completed"
    
    title = models.CharField(max_length=255)
    description = models.TextField(blank=True)
    date = models.DateTimeField()
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.SCHEDULED
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_board_meetings",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-date", "-id"]

    def __str__(self):
        return f"{self.title} ({self.date:%Y-%m-%d})"


class BoardMeetingAgendaItem(models.Model):
    """An agenda item discussed in a board meeting."""
    
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        DISCUSSED = "discussed", "Discussed"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"
    
    board_meeting = models.ForeignKey(
        BoardMeeting,
        on_delete=models.CASCADE,
        related_name="agenda_items",
    )
    title = models.CharField(max_length=255)
    description = models.TextField(blank=True)
    requisition = models.ForeignKey(
        "requisitions.Requisition",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="board_agenda_items",
    )
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.PENDING
    )
    vote_result = models.CharField(max_length=20, blank=True)
    voted_by = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        related_name="board_votes",
        blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return f"{self.title} - {self.get_status_display()}"


class BoardInvitation(models.Model):
    requisition = models.ForeignKey(
        "requisitions.Requisition", on_delete=models.PROTECT, related_name="board_invitations",
    )
    invited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="sent_board_invitations",
    )
    accepted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="accepted_board_invitations",
        null=True, blank=True,
    )
    full_name = models.CharField(max_length=150)
    email = models.EmailField()
    nonce = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    invited_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    decision_due = models.DateField(null=True, blank=True)
    message = models.TextField(blank=True)
    last_sent_at = models.DateTimeField(null=True, blank=True)
    delivery_status = models.CharField(max_length=6, default="FAILED")
    last_error = models.CharField(max_length=255, blank=True)
    accepted_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    @property
    def status(self):
        if self.revoked_at:
            return "REVOKED"
        if self.accepted_at:
            return "ACCEPTED"
        if self.expires_at <= timezone.now():
            return "EXPIRED"
        return "PENDING"

class BoardBallot(models.Model):
    requisition = models.ForeignKey("requisitions.Requisition", on_delete=models.PROTECT)
    level = models.ForeignKey("approvals.ApprovalLevel", on_delete=models.PROTECT)
    submitted_at = models.DateTimeField()
    electorate = models.JSONField()
    closed_at = models.DateTimeField(null=True, blank=True)
    outcome = models.CharField(max_length=10, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["requisition", "level", "submitted_at"], name="unique_board_ballot_per_submission",
            ),
        ]


class BoardVote(models.Model):
    ballot = models.ForeignKey(BoardBallot, on_delete=models.PROTECT, related_name="votes")
    member = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    email = models.EmailField()
    choice = models.CharField(max_length=10)
    comment = models.TextField(blank=True)
    receipt = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["ballot", "member"], name="unique_board_vote_per_member"),
            models.UniqueConstraint(fields=["ballot", "email"], name="unique_board_vote_per_email"),
        ]


class BoardClarification(models.Model):
    """A Board review question, scoped to one submission and approval stage."""
    requisition = models.ForeignKey("requisitions.Requisition", on_delete=models.PROTECT)
    level = models.ForeignKey("approvals.ApprovalLevel", on_delete=models.PROTECT)
    submitted_at = models.DateTimeField()
    member = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    question = models.TextField()
    response = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
                                    null=True, blank=True, related_name="resolved_board_questions")


class BoardReviewDeadline(models.Model):
    """CFO-managed deadline for all voters in a particular submission."""
    requisition = models.ForeignKey("requisitions.Requisition", on_delete=models.PROTECT)
    submitted_at = models.DateTimeField()
    decision_due = models.DateField()
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["requisition", "submitted_at"], name="unique_board_deadline_per_submission")]
