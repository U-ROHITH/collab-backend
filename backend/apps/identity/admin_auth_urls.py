from django.urls import path

from apps.identity.admin_auth_views import AdminLoginView, AdminLogoutView, AdminMfaVerifyView
from apps.identity.admin_mfa import (
    AdminMfaResetConfirmView,
    AdminMfaResetView,
    AdminMfaSetupConfirmView,
    AdminMfaSetupView,
)

urlpatterns = [
    path("login/", AdminLoginView.as_view(), name="admin_login"),
    path("mfa/verify/", AdminMfaVerifyView.as_view(), name="admin_mfa_verify"),
    path("mfa/setup/", AdminMfaSetupView.as_view(), name="admin_mfa_setup"),
    path("mfa/setup/confirm/", AdminMfaSetupConfirmView.as_view(), name="admin_mfa_setup_confirm"),
    path("mfa/reset/", AdminMfaResetView.as_view(), name="admin_mfa_reset"),
    path("mfa/reset/confirm/", AdminMfaResetConfirmView.as_view(), name="admin_mfa_reset_confirm"),
    path("logout/", AdminLogoutView.as_view(), name="admin_logout"),
]
