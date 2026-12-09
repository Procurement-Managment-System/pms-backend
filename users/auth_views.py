import json

from django.contrib.auth import authenticate, get_user_model, login, logout
from django.http import JsonResponse
from django.middleware.csrf import get_token
from django.views.decorators.csrf import csrf_protect, ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_POST

from .login_throttle import THROTTLED_MESSAGE, check_login_attempt


User = get_user_model()


def _user_data(user):
    data = {
        "id": str(user.pk),
        "email": user.email,
        "name": user.get_full_name().strip() or user.username,
        "roles": list(
            user.groups.order_by("name").values_list("name", flat=True)
        ),
    }
    from requisitions.services import is_shop_budget_holder

    if "Budget Holder" not in data["roles"] and (
        user.owned_campuses.filter(is_active=True, activation_pending=False).exists()
        or is_shop_budget_holder(user)
    ):
        data["roles"].append("Budget Holder")
    if user.reviewer_assignments.exists() or user.reviewed_shops.exists():
        data["roles"].append("Reviewer")
    if user.groups.filter(name__iexact="Supplier").exists():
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
        "user": _user_data(request.user) if authenticated else None,
        "csrfToken": get_token(request),
    }


def _json_body(request):
    try:
        data = json.loads(request.body or b"{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None

    return data if isinstance(data, dict) else None


@require_GET
@ensure_csrf_cookie
def session_view(request):
    return JsonResponse(_session_data(request))


@require_POST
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

    if user is None:
        return JsonResponse(
            {"detail": "Invalid username/email or password."},
            status=401,
        )

    login(request, user)

    return JsonResponse(_session_data(request))


@require_POST
@csrf_protect
def logout_view(request):
    logout(request)

    return JsonResponse(_session_data(request))
