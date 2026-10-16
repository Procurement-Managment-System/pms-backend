from django.urls import path

from .views import (
    RequisitionDetailView,
    RequisitionListCreateView,
    RequisitionSubmitView,
)

urlpatterns = [
    path("", RequisitionListCreateView.as_view()),
    path("<int:pk>/", RequisitionDetailView.as_view()),
    path("<int:pk>/submit/", RequisitionSubmitView.as_view()),
]