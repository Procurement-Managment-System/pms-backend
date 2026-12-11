
from django.urls import path
from .structure import OrganisationApproversView, OrganisationStructureView
from .user_assignments import UserOrganisationAssignmentView
from .organisation_import import OrganisationImportView

from .views import (
    RequisitionLookupView,
    AssignableUserListView,
    AssignedCostCenterListView,
    AssignDepartmentHeadView,
    DepartmentDetailView,
    DepartmentListCreateView,
    DepartmentMembershipDetailView,
    DepartmentMembershipListCreateView,
    CampusDetailView,
    CampusListCreateView,
    CostCenterDetailView,
    CostCenterListCreateView,
    RemoveDepartmentHeadView,
)

urlpatterns = [
    path("organisation-structure/<str:kind>/<int:pk>/approvers/", OrganisationApproversView.as_view(), name="organisation-approvers"),
    path("organisation-structure/<str:kind>/", OrganisationStructureView.as_view(), name="organisation-structure"),
    path("organisation-structure/<str:kind>/<int:pk>/", OrganisationStructureView.as_view(), name="organisation-structure-detail"),
    path('organisation-import/', OrganisationImportView.as_view(), name='organisation-import'),
    path("user-organisation-assignments/", UserOrganisationAssignmentView.as_view(), name="user-organisation-assignments"),
    path("user-organisation-assignments/<int:pk>/", UserOrganisationAssignmentView.as_view(), name="user-organisation-assignment"),
    path("requisition-lookups/<str:kind>/", RequisitionLookupView.as_view(), name="requisition-lookup"),
    path("campuses/", CampusListCreateView.as_view(), name="campus-list"),
    path("campuses/<int:pk>/", CampusDetailView.as_view(), name="campus-detail"),

    path("cost-centers/assigned/", AssignedCostCenterListView.as_view(), name="assigned-cost-center-list"),
    path("cost-centers/", CostCenterListCreateView.as_view(), name="cost-center-list"),
    path("cost-centers/<int:pk>/", CostCenterDetailView.as_view(), name="cost-center-detail"),

    path("departments/", DepartmentListCreateView.as_view(), name="department-list"),
    path("departments/<int:pk>/", DepartmentDetailView.as_view(), name="department-detail"),

    path(
        "departments/<int:pk>/assign-head/",
        AssignDepartmentHeadView.as_view(),
        name="department-assign-head",
    ),
    path(
        "departments/<int:pk>/remove-head/",
        RemoveDepartmentHeadView.as_view(),
        name="department-remove-head",
    ),

    path(
        "department-memberships/",
        DepartmentMembershipListCreateView.as_view(),
        name="department-membership-list",
    ),
    path(
        "department-memberships/<int:pk>/",
        DepartmentMembershipDetailView.as_view(),
        name="department-membership-detail",
    ),

    path(
        "department-head-candidates/",
        AssignableUserListView.as_view(),
        name="department-head-candidates",
    ),
]
