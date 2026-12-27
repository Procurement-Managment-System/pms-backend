from django.urls import path

from .auth_views import login_view, logout_view, session_view
from .catalogue_views import RoleCatalogueDetailView, RoleCatalogueSyncView, RoleCatalogueView
from .views import (
    PersonalProfileView,
    RoleDetailView,
    RoleListCreateView,
    UserDetailView,
    UserListCreateView,
    UserManagementView,
)

urlpatterns = [
    # Native PMS authentication
    path("auth/session/", session_view, name="auth-session"),
    path("auth/login/", login_view, name="auth-login"),
    path("auth/logout/", logout_view, name="auth-logout"),

    # User and role management
    path("users/me/", PersonalProfileView.as_view(), name="personal-profile"),
    # PMS's roles and permissions as GreenHill Auth stores them.
    path("roles/permissions/", RoleCatalogueView.as_view(), name="role-catalogue"),
    path("roles/permissions/sync/", RoleCatalogueSyncView.as_view(), name="role-catalogue-sync"),
    path("roles/permissions/<int:role_id>/", RoleCatalogueDetailView.as_view(), name="role-catalogue-detail"),
    path("roles/", RoleListCreateView.as_view(), name="role-list"),
    path("roles/<int:pk>/", RoleDetailView.as_view(), name="role-detail"),
    path("users/management/", UserManagementView.as_view(), name="user-management"),
    path("users/", UserListCreateView.as_view(), name="user-list"),
    path("users/<int:pk>/", UserDetailView.as_view(), name="user-detail"),
]
