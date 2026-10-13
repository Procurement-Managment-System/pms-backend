from django.urls import path

from .views import (
    AssignableUserListView,
    AssignDepartmentHeadView,
    DepartmentDetailView,
    DepartmentListCreateView,
    RemoveDepartmentHeadView,
)

urlpatterns = [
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
