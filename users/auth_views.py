import json
from urllib.parse import urlencode

from django.conf import settings

from django.contrib.auth import authenticate, get_user_model, login, logout
from django.http import JsonResponse
from django.middleware.csrf import get_token
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect, ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_POST

from shared_auth.sessions import SSO_SESSION_KEY, is_supplier_password_user
from core.workspace import assigned_workspaces
from shared_auth.grants import is_supplier_account, pms_permissions, reviewed_shop_ids

from .login_throttle import THROTTLED_MESSAGE, check_login_attempt


User = get_user_model()


def _user_data(user, *, from_sso=False, google_picture=""):
    data = {
        "id": str(user.pk),
        "email": user.email,
        "name": user.get_full_name().strip() or user.username,
        "photo_url": google_picture if from_sso else (user.photo_url or ""),
        "roles": list(
            user.groups.order_by("name").values_list("name", flat=True)
        ),
        "permissions": sorted(pms_permissions(user)),
        "workspaces": assigned_workspaces(user),
    }
    from requisitions.services import is_shop_budget_holder

    if "Budget Holder" not in data["roles"] and (
        user.owned_campuses.filter(is_active=True, activation_pending=False).exists()
        or is_shop_budget_holder(user)
    ):
        data["roles"].append("Budget Holder")
    from departments.reviewers import reviewer_scopes
    if "Reviewer" not in data["roles"] and (reviewer_scopes(user).exists() or reviewed_shop_ids(user)):
        data["roles"].append("Reviewer")
    if is_supplier_account(user):
        from suppliers.services import get_supplier_for_user

        supplier = get_supplier_for_user(user)
        if supplier is not None:
            data["supplier"] = {
                "id": supplier.pk,
                "name": supplier.name,
                "status": supplier.status,
            }
    return data


def _session_data(request):
    authenticated = request.user.is_authenticated

    return {
        "authenticated": authenticated,
        "ssoEnabled": settings.PMS_SSO_ENABLED,
        "authMethod": "greenhill" if authenticated and SSO_SESSION_KEY in request.session else None,
        "user": _user_data(
            request.user,
            from_sso=SSO_SESSION_KEY in request.session,
            google_picture=request.session.get(SSO_SESSION_KEY, {}).get("google_picture", ""),
        ) if authenticated else None,
        "csrfToken": get_token(request),
    }


def _json_body(request):
    try:
        data = json.loads(request.body or b"{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None

    return data if isinstance(data, dict) else None


@require_GET
@never_cache
@ensure_csrf_cookie
def session_view(request):
    return JsonResponse(_session_data(request))


@require_POST
@never_cache
@csrf_protect
def login_view(request):
    data = _json_body(request)

    if data is None:
        return JsonResponse(
            {"detail": "Invalid JSON request."},
            status=400,
        )

    identifier = (
        data.get("identifier")
        or data.get("username")
        or data.get("email")
        or ""
    )
    password = data.get("password")

    if not isinstance(identifier, str) or not isinstance(password, str):
        return JsonResponse(
            {"detail": "Username/email and password are required."},
            status=400,
        )

    identifier = identifier.strip()

    if not identifier or not password:
        return JsonResponse(
            {"detail": "Username/email and password are required."},
            status=400,
        )

    wait = check_login_attempt(request, identifier)
    if wait is not None:
        response = JsonResponse({"detail": THROTTLED_MESSAGE}, status=429)
        response["Retry-After"] = str(wait)
        return response

    login_username = identifier

    if "@" in identifier:
        matching_users = User.objects.filter(email__iexact=identifier)

        if matching_users.count() > 1:
            return JsonResponse(
                {"detail": "Invalid username/email or password."},
                status=401,
            )

        matching_user = matching_users.first()

        if matching_user:
            login_username = matching_user.username

    user = authenticate(
        request,
        username=login_username,
        password=password,
    )

    if user is None or (settings.PMS_SSO_ENABLED and not is_supplier_password_user(user)):
        return JsonResponse(
            {"detail": "Invalid username/email or password."},
            status=401,
        )

    login(request, user)

    return JsonResponse(_session_data(request))


@require_POST
@never_cache
@csrf_protect
def logout_view(request):
    sso_session = SSO_SESSION_KEY in request.session
    logout(request)

    data = _session_data(request)
    if sso_session:
        query = urlencode({"next": settings.OIDC_POST_LOGOUT_REDIRECT_URI})
        data["redirectTo"] = f"{settings.OIDC_LOGOUT_URL}?{query}"
    return JsonResponse(data)
