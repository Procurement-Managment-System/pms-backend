"""
URL configuration for core project.
"""
from dashboard.views import FrontendAdminDashboardView
from django.contrib import admin
from django.urls import include, path
from core.permissions import IsInternalUser, IsNotStoreManager
from drf_spectacular.views import (
    SpectacularAPIView,
    SpectacularRedocView,
    SpectacularSwaggerView,
)

from rest_framework.permissions import AllowAny

from dashboard.views import AdminUserRoleAssignmentView
from dashboard.urls import department_urlpatterns, finance_urlpatterns, procurement_urlpatterns
from notifications.urls import finance_urlpatterns as finance_notification_urlpatterns
from catalogue.urls import frontend_urlpatterns as catalogue_frontend_urls
from suppliers.urls import frontend_urlpatterns as supplier_frontend_urls
from requisitions.views import PurchaseOrderDetailView, PurchaseOrderListView, PurchaseOrderDispatchView, PurchaseOrderDeliveryUpdateListView

from core.health import liveness, readiness
from requisitions.budget_holder_orders import BudgetHolderPurchaseOrderDetailView, BudgetHolderPurchaseOrderListView
from requisitions.budget_holder_overview import BudgetHolderOverviewView
from requisitions.finance_budgets import BudgetFinancialYearListView, CostCentreBudgetListView

urlpatterns = [
    path("healthz", liveness, name="healthz"),
    path("healthz/ready", readiness, name="healthz-ready"),
    path("api/budget-holder/purchase-orders/", BudgetHolderPurchaseOrderListView.as_view(), name="budget-holder-purchase-order-list"),
    path(
        "api/budget-holder/purchase-orders/<int:pk>/",
        BudgetHolderPurchaseOrderDetailView.as_view(), name="budget-holder-purchase-order-detail",
    ),
    path(
        "api/budget-holder/budget-overview/",
        BudgetHolderOverviewView.as_view(), name="budget-holder-budget-overview",
    ),
    path("api/finance/budget-financial-years/", BudgetFinancialYearListView.as_view(), name="finance-budget-financial-years"),
    path("api/finance/cost-centre-budgets/", CostCentreBudgetListView.as_view(), name="finance-cost-centre-budgets"),
    path("api/contracts/", include("contracts.urls")),
    path("api/frontend/", include(catalogue_frontend_urls)),
    path("api/frontend/", include(supplier_frontend_urls)),
    path("api/department/", include(department_urlpatterns)),
    path("api/finance/", include(finance_urlpatterns)),
    path("api/finance/", include(finance_notification_urlpatterns)),
    path("api/finance/", include("invoices.urls")),
    path("api/procurement/", include(procurement_urlpatterns)),
    path("admin/dashboard/", include("dashboard.urls")),
    path(
        "admin/users/<int:user_id>/role",
        AdminUserRoleAssignmentView.as_view(),
        name="admin-user-role-assign",
    ),
    path(
        "api/admin/users/<int:user_id>/role",
        AdminUserRoleAssignmentView.as_view(),
        name="api-admin-user-role-assign",
    ),
    path("admin/", admin.site.urls),
    path(
        "api/schema/",
        SpectacularAPIView.as_view(
        permission_classes=[AllowAny], authentication_classes=[]), name="schema"
    ),
    
    path(
        
        "api/docs/",
        SpectacularSwaggerView.as_view(
            url_name="schema",
            permission_classes=[IsInternalUser, IsNotStoreManager],
        ),
        name="api-docs",
    ),
    path("", SpectacularSwaggerView.as_view(url_name="schema"), name="swagger-ui"),
    
    path(
        "api/redoc/",
        SpectacularRedocView.as_view(
            url_name="schema",
            permission_classes=[IsInternalUser, IsNotStoreManager],
        ),
        name="redoc",
    ),
    path("api/", include("configuration.urls")),
    path("api/", include("approvals.urls")),
    path("api/", include("notifications.urls")),
    path("api/", include("audit.urls")),
    path("api/", include("departments.urls")),
    path("api/", include("reports.urls")),
    path("api/", include("users.urls")),
    path("api/", include("suppliers.urls")),
    path("api/", include("catalogue.urls")),
    path(
        "api/purchase-orders/",
        PurchaseOrderListView.as_view(),
        name="purchase-order-list",
    ),
    path(
        "api/purchase-orders/<int:pk>/",
        PurchaseOrderDetailView.as_view(),
        name="purchase-order-detail",
    ),
    path(
        "api/purchase-orders/<int:pk>/dispatch/",
        PurchaseOrderDispatchView.as_view(),
        name="purchase-order-dispatch",
    ),
    path(
        "api/purchase-orders/<int:pk>/delivery-updates/",
        PurchaseOrderDeliveryUpdateListView.as_view(),
        name="purchase-order-delivery-update-list",
    ),
    path("api/requisitions/", include("requisitions.urls")),
    path("api/stores/", include("stores.urls")),
    path("api/", include("deliveries.urls")),
    path("api/evaluations/", include("evaluations.urls")),
    path("api/admin/dashboard/", include("dashboard.urls")),
    path(
        "api/frontend/dashboard/",
        FrontendAdminDashboardView.as_view(),
        name="shared-auth-frontend-dashboard",
    ),
]
