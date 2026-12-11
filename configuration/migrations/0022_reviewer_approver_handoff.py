from django.db import migrations


def normalize_handoff(apps, schema_editor):
    alias = schema_editor.connection.alias
    ApprovalLevel = apps.get_model("approvals", "ApprovalLevel")
    WorkflowRoute = apps.get_model("configuration", "WorkflowRoute")
    WorkflowRouteStage = apps.get_model("configuration", "WorkflowRouteStage")
    EscalationRule = apps.get_model("configuration", "EscalationRule")
    ApprovalRule = apps.get_model("approvals", "ApprovalRule")

    def normalized(value):
        return " ".join((value or "").lower().replace("_", " ").replace("-", " ").split())

    def level_for(role, name, order, aliases):
        matches = list(ApprovalLevel.objects.using(alias).order_by("pk"))
        match = next(
            (level for level in matches if normalized(level.role) == normalized(role)),
            None,
        ) or next((level for level in matches if normalized(level.role) in aliases), None)
        if match is None:
            return ApprovalLevel.objects.using(alias).create(
                name=name, role=role, order=order, is_active=True,
            )
        match.name = name
        match.role = role
        match.order = order
        match.is_active = True
        match.save(using=alias, update_fields=["name", "role", "order", "is_active"])
        return match

    # Put all existing rows in a temporary, unique order range first. This
    # prevents collisions when both a legacy role and its new canonical role
    # already occupy one of the target (order, role) pairs.
    levels = list(ApprovalLevel.objects.using(alias).order_by("pk"))
    # This migration normalizes already-configured installations. A clean
    # database has no workflow rows to migrate; let the idempotent seed command
    # create the defaults so tests and fresh installs don't inherit test data.
    if not levels:
        return
    temporary_order = max((level.order for level in levels), default=0) + 100
    for index, level in enumerate(levels):
        level.order = temporary_order + index
        level.save(using=alias, update_fields=["order"])

    reviewer = level_for("Reviewer", "Reviewer", 1, {"department head", "head of department"})
    approver = level_for("Approver", "Approver", 2, {"budget holder"})
    finance = level_for("Finance", "Finance", 3, {"finance officer"})
    procurement = level_for("Procurement Officer", "Procurement", 4, {"procurement", "procurement officer"})
    committee = level_for("Evaluation Committee", "Evaluation Committee", 5, set())
    procurement_manager = level_for("Procurement Manager", "Procurement Manager", 6, set())

    for rule in ApprovalRule.objects.using(alias).filter(name="Up to Micro Threshold"):
        rule.level = approver
        rule.save(using=alias, update_fields=["level"])
    EscalationRule.objects.using(alias).filter(approval_level=approver, name__icontains="Budget Holder").update(
        name="Approver SLA",
    )

    for code in ("GOODS", "SERVICES", "EMERGENCY"):
        route = WorkflowRoute.objects.using(alias).filter(code=code).first()
        if route is None:
            continue
        stages = list(WorkflowRouteStage.objects.using(alias).filter(route=route).select_related("approval_level").order_by("order", "pk"))
        downstream = [stage for stage in stages if normalized(stage.approval_level.role if stage.approval_level_id else "") not in {
            "reviewer", "department head", "head of department", "approver", "budget holder", "finance", "finance officer",
        }]
        desired = [
            (reviewer, "Reviewer Review", False, True),
            (approver, "Approver Review", False, True),
            (finance, "Finance Validation", False, True),
        ] + [
            (stage.approval_level, stage.name, stage.is_parallel, stage.is_required)
            for stage in downstream
        ]
        for stage in stages:
            stage.order += 1000
            stage.save(using=alias, update_fields=["order"])
        while len(stages) < len(desired):
            stages.append(WorkflowRouteStage.objects.using(alias).create(route=route, order=2000 + len(stages), name=""))
        for index, (stage, (level, name, is_parallel, is_required)) in enumerate(zip(stages, desired), start=1):
            stage.order = index
            stage.approval_level = level
            stage.name = name
            stage.is_parallel = is_parallel
            stage.is_required = is_required
            stage.save(using=alias, update_fields=["order", "approval_level", "name", "is_parallel", "is_required"])
        for stage in stages[len(desired):]:
            stage.delete(using=alias)


class Migration(migrations.Migration):
    dependencies = [
        ("approvals", "0003_combined_sourcing_documents"),
        ("configuration", "0021_archiveddocument_and_more"),
    ]

    operations = [
        migrations.RunPython(normalize_handoff, migrations.RunPython.noop),
    ]
