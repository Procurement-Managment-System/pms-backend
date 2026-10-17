from django.urls import path

from . import views

app_name = 'shared_auth'

urlpatterns = [
    path('login/', views.LoginView.as_view(), name='login'),
    path('callback/', views.CallbackView.as_view(), name='callback'),
    path('session/', views.SessionView.as_view(), name='session'),
    path('logout/', views.LogoutView.as_view(), name='logout'),
]