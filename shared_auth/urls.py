from django.urls import path

from . import views

app_name = "shared_auth"

urlpatterns = [
    path("sso/login/", views.login_view, name="login"),
    path("callback/", views.callback_view, name="callback"),
]
