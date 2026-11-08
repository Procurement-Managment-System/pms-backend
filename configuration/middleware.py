

class EffectiveDateMiddleware:
    """Bring approved organisation records up to date before API reads/writes."""

    def __init__(self, get_response):
        self.get_response = get_response
        self.checked_date = None

    def __call__(self, request):
        from .services import organisation_today
        today = organisation_today()
        if request.path.startswith("/api/") and self.checked_date != today:
            from .services import activate_due_organisations
            activate_due_organisations(today)
            self.checked_date = today
        return self.get_response(request)
