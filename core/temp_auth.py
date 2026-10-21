from django.contrib.auth import get_user_model


def current_user(request):
    # TEMPORARY: authentication is switched off, so fall back to the first
    # active user. Remove this file and go back to request.user when auth is connected.
    if request.user.is_authenticated:
        return request.user
    return get_user_model().objects.filter(is_active=True).order_by("id").first()