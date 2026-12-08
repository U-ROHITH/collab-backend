from django.urls import include, path

from apps.identity.admin_mfa import AdminTeamListView, AdminTeamMfaResetView
from apps.realtime.views import AdminRealtimeTicketView

urlpatterns = [
    path("auth/", include("apps.identity.admin_auth_urls")),
    path("users/", include("apps.identity.admin_user_urls")),
    path("realtime/ticket/", AdminRealtimeTicketView.as_view(), name="admin_realtime_ticket"),
    path("team/", AdminTeamListView.as_view(), name="admin_team_list"),
    path("team/<uuid:admin_id>/mfa/reset/", AdminTeamMfaResetView.as_view(), name="admin_team_mfa_reset"),
    path("verifications/", include("apps.kyc.admin_urls")),
    path("campaigns/", include("apps.campaigns.admin_urls")),
    path("moderation/", include("apps.moderation.admin_urls")),
    path("finance/", include("apps.money.admin_urls")),
    path("system/", include("apps.identity.admin_system_urls")),
    path("support/", include("apps.support.admin_urls")),
]
