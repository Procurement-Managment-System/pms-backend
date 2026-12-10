from django.urls import path

from .views import (
    AssignableUserListView,
    AssignDepartmentHeadView,
    DepartmentDetailView,
    DepartmentListCreateView,
    CampusDetailView,
    CampusListCreateView,
    CostCenterDetailView,
    CostCenterListCreateView,
    RemoveDepartmentHeadView,
    ReviewerAssignmentListCreateView,
    ReviewerAssignmentDetailView,
)

urlpatterns = [
    path("organisation-structure/reviewers/", ReviewerAssignmentListCreateView.as_view(), name="reviewer-assignment-list"),
    path("organisation-structure/reviewers/<int:pk>/", ReviewerAssignmentDetailView.as_view(), name="reviewer-assignment-detail"),
    path("campuses/", CampusListCreateView.as_view(), name="campus-list"),
    path("campuses/<int:pk>/", CampusDetailView.as_view(), name="campus-detail"),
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
        "department-head-candidates/",
        AssignableUserListView.as_view(),
        name="department-head-candidates",
    ),
]
