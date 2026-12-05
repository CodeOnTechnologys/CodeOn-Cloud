from django.urls import path

from . import views

app_name = "accounts"

urlpatterns = [
    path("login/", views.login_view, name="login"),
    path("logout/", views.logout_view, name="logout"),
    path("security/", views.security_view, name="security"),
    path("security/password/", views.password_change_view, name="password_change"),
    path("security/sessions/<int:session_id>/revoke/", views.revoke_session_view, name="revoke_session"),
    path("security/sessions/revoke-others/", views.revoke_other_sessions_view, name="revoke_other_sessions"),
]
