from django.urls import path

from .views import (
    AdminDashboardSummaryView,
    DepartmentDashboardView,
    FrontendAdminDashboardView,
)

urlpatterns = [
    path("", FrontendAdminDashboardView.as_view(), name="frontend-admin-dashboard"),
    path("summary/", AdminDashboardSummaryView.as_view(), name="admin-dashboard-summary"),
]


# Included separately so department routes keep their established API prefix.
department_urlpatterns = [
    path("dashboard/", DepartmentDashboardView.as_view(), name="department-dashboard"),
]
