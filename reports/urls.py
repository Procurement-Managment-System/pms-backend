from django.urls import path

from .views import (
    ReportDetailView,
    ReportExportView,
    ReportListCreateView,
    ReportTypeListView,
)

urlpatterns = [
    path("reports/types/", ReportTypeListView.as_view(), name="report-types"),
    path("reports/", ReportListCreateView.as_view(), name="report-list-create"),
    path("reports/<int:pk>/", ReportDetailView.as_view(), name="report-detail"),
    path("reports/<int:pk>/export/", ReportExportView.as_view(), name="report-export"),
    
]
