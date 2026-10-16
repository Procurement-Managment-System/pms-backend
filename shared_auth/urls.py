from django.urls import path

from . import views

app_name = 'shared_auth'

urlpatterns = [
    path('login/', views.login_view, name='login'),
    path('callback/', views.callback_view, name='callback'),
    path('session/', views.session_view, name='session'),
    path('logout/', views.logout_view, name='logout'),
]