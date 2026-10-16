from .models import Requisition

# Placeholder branch names. Replace with the real ones from the user-flow deck.
WORKFLOW_BRANCHES = {
    Requisition.RequestType.GOODS: "goods_branch",
    Requisition.RequestType.SERVICES: "services_branch",
}


def route_requisition(requisition):
    """Send a requisition down the Goods or Services branch."""
    branch = WORKFLOW_BRANCHES[requisition.request_type]
    requisition.status = Requisition.Status.SUBMITTED
    requisition.save(update_fields=["status", "updated_at"])
    # TODO: create the approval step for this branch (approvals app)
    # TODO: send notification and audit record
    return branch