from django.urls import path

from .views import AdminDashboardSummaryView, FrontendAdminDashboardView

urlpatterns = [
    path("", FrontendAdminDashboardView.as_view(), name="frontend-admin-dashboard"),
    path("summary/", AdminDashboardSummaryView.as_view(), name="admin-dashboard-summary"),
]
