from django.contrib import admin

from .models import (
    CommercialSubmissionScore,
    EvaluationAccessToken,
    EvaluationCommitteeMember,
    EvaluationConflictOfInterestDeclaration,
    SupplierEvaluation,
    TechnicalSubmissionScore,
)


class LegacyEvaluationReadOnlyAdmin(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


for model in (
    EvaluationCommitteeMember,
    EvaluationAccessToken,
    SupplierEvaluation,
    EvaluationConflictOfInterestDeclaration,
    TechnicalSubmissionScore,
    CommercialSubmissionScore,
):
    admin.site.register(model, LegacyEvaluationReadOnlyAdmin)
