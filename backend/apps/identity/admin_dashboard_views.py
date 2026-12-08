from django.db.models import Count, Q, Sum
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.brands.models import Brand
from apps.campaigns.models import Campaign, ModerationStatus
from apps.core.audit import verify_audit_chain
from apps.core.query import count_many
from apps.creators.models import Creator
from apps.identity.models import AdminRole, AuditLog, User, UserStatus
from apps.identity.permissions import RequireAdminRoles
from apps.kyc.models import VerificationRequest, VerificationStatus
from apps.moderation.models import AbuseReport, AbuseReportStatus, BidAlert, BidAlertStatus
from apps.notifications.models import Notification
from apps.orders.admin_views import ESCROW_HELD_STATUSES
from apps.orders.models import Dispute, DisputeStatus, Order, OrderStatus
from apps.orders.phases import PHASE_FILTERS
from apps.support.models import SupportTicket, TicketStatus


class AdminDashboardAccountsOutput(serializers.Serializer):
    totalUsers = serializers.IntegerField()  # noqa: N815
    creators = serializers.IntegerField()
    brands = serializers.IntegerField()
    suspended = serializers.IntegerField()


class AdminDashboardOrdersOutput(serializers.Serializer):
    live = serializers.IntegerField()
    byStatus = serializers.DictField(child=serializers.IntegerField())  # noqa: N815
    escrowHeld = serializers.IntegerField()  # noqa: N815


class AdminDashboardVerificationsOutput(serializers.Serializer):
    pending = serializers.IntegerField()
    overSla = serializers.IntegerField()  # noqa: N815
    top = serializers.ListField(child=serializers.DictField())


class AdminDashboardCampaignsOutput(serializers.Serializer):
    pending = serializers.IntegerField()
    oldestSubmittedAt = serializers.DateTimeField(allow_null=True)  # noqa: N815


class AdminDashboardReportsOutput(serializers.Serializer):
    open = serializers.IntegerField()
    totalFlags = serializers.IntegerField()  # noqa: N815
    top = serializers.ListField(child=serializers.DictField())


class AdminDashboardDisputesOutput(serializers.Serializer):
    open = serializers.IntegerField()
    next = serializers.DictField(allow_null=True)


class AdminDashboardAlertsOutput(serializers.Serializer):
    active = serializers.IntegerField()
    recent = serializers.ListField(child=serializers.DictField())


class AdminDashboardAuditChainOutput(serializers.Serializer):
    ok = serializers.BooleanField()
    count = serializers.IntegerField()


class AdminDashboardRecentAuditItem(serializers.Serializer):
    id = serializers.CharField()
    action = serializers.CharField()
    actorEmail = serializers.CharField()  # noqa: N815
    target = serializers.CharField()
    timestamp = serializers.DateTimeField()


class AdminDashboardOutput(serializers.Serializer):
    accounts = AdminDashboardAccountsOutput()
    orders = AdminDashboardOrdersOutput()
    verifications = AdminDashboardVerificationsOutput()
    campaigns = AdminDashboardCampaignsOutput()
    reports = AdminDashboardReportsOutput()
    disputes = AdminDashboardDisputesOutput()
    alerts = AdminDashboardAlertsOutput()
    recentAudit = AdminDashboardRecentAuditItem(many=True)  # noqa: N815
    auditChain = AdminDashboardAuditChainOutput()  # noqa: N815


class AdminCountsOutput(serializers.Serializer):
    verifications = serializers.IntegerField()
    campaigns = serializers.IntegerField()
    disputes = serializers.IntegerField()
    reports = serializers.IntegerField()
    alerts = serializers.IntegerField()
    notifications = serializers.IntegerField()
    support = serializers.IntegerField()


CHAIN_STATUS_TTL_SECONDS = 300


def _cached_chain_status() -> dict[str, object]:
    """Checking the chain reads every audit row, so the dashboard reuses a result for a few minutes.
    /audit-log/verify/ always checks the full chain."""
    from django.core.cache import cache

    cached = cache.get("admin:audit_chain_status")
    if cached is None:
        ok, count, _ = verify_audit_chain()
        cached = {"ok": ok, "count": count}
        cache.set("admin:audit_chain_status", cached, CHAIN_STATUS_TTL_SECONDS)
    return cached


def _platform_rates() -> tuple[float, float]:
    from apps.money.models import PlatformRule

    rule = PlatformRule.objects.filter(key="default").first()
    if rule is None:
        return 10.0, 2.0
    return float(rule.commission_pct), float(rule.gateway_pct)


def _dashboard_counts() -> dict[str, int]:
    """Every standalone count on the dashboard, fetched in one round trip."""
    from apps.kyc.models import KycStatus

    creators = Creator.objects.exclude(user__status=UserStatus.DEACTIVATED)
    brands = Brand.objects.exclude(owner__status=UserStatus.DEACTIVATED)
    return count_many(
        creators_active=creators.filter(user__status=UserStatus.ACTIVE),
        creators_suspended=creators.filter(user__status=UserStatus.SUSPENDED),
        brands_active=brands.filter(owner__status=UserStatus.ACTIVE),
        brands_suspended=brands.filter(owner__status=UserStatus.SUSPENDED),
        brands_unverified=brands.exclude(owner__kyc__status=KycStatus.VERIFIED),
        campaigns_pending=Campaign.objects.filter(moderation_status=ModerationStatus.PENDING_REVIEW),
        reports_open=AbuseReport.objects.filter(
            status__in=[AbuseReportStatus.PENDING, AbuseReportStatus.INVESTIGATING]
        ),
        reports_total=AbuseReport.objects.all(),
        disputes_open=Dispute.objects.filter(status=DisputeStatus.OPEN),
        alerts_active=BidAlert.objects.filter(status__in=[BidAlertStatus.PENDING, BidAlertStatus.FROZEN]),
    )


def _headline(escrow_held: int, phases: dict[str, int], counts: dict[str, int]) -> dict[str, object]:
    """The home dashboard's headline tiles (the nested sections below stay for older consoles)."""
    commission_pct, gateway_pct = _platform_rates()
    return {
        "creators": {"active": counts["creators_active"], "suspended": counts["creators_suspended"]},
        "brands": {
            "active": counts["brands_active"],
            "suspended": counts["brands_suspended"],
            "unverified": counts["brands_unverified"],
        },
        "liveOrders": sum(phases[name] for name in PHASE_FILTERS),
        "ordersByPhase": phases,
        "escrowHeld": escrow_held,
        "commissionPct": commission_pct,
        "gatewayPct": gateway_pct,
    }


@extend_schema(tags=["Admin - System"])
class AdminDashboardView(APIView):
    """Aggregate command dashboard metrics across accounts, orders, escrow, verifications,
    campaigns, reports, disputes, and audit integrity.
    """

    permission_classes = [RequireAdminRoles(AdminRole.SUPER_ADMIN, AdminRole.TRUST_SAFETY, AdminRole.FINANCE)]

    @extend_schema(responses={200: AdminDashboardOutput})
    def get(self, request: Request) -> Response:
        now = timezone.now()
        counts = _dashboard_counts()

        # 1. Accounts
        from apps.identity.models import Role

        accounts_data = User.objects.aggregate(
            totalUsers=Count("id"),
            creators=Count("id", filter=Q(role=Role.CREATOR, creator__isnull=False)),
            brands=Count("id", filter=Q(role=Role.BRAND, brand__isnull=False)),
            suspended=Count("id", filter=Q(status=UserStatus.SUSPENDED)),
        )

        # 2. Orders (one grouped query)
        live = (OrderStatus.FUNDED, OrderStatus.DRAFT_SUBMITTED, OrderStatus.REVISION_REQUESTED, OrderStatus.APPROVED)
        order_aggs = {st: Count("id", filter=Q(status=st)) for st in OrderStatus.values}
        order_aggs["_live"] = Count("id", filter=Q(status__in=live))
        order_aggs["_escrow"] = Sum("subtotal_paise", filter=Q(status__in=ESCROW_HELD_STATUSES))
        order_aggs.update({f"_phase_{name}": Count("id", filter=q) for name, q in PHASE_FILTERS.items()})
        totals = Order.objects.aggregate(**order_aggs)
        phases = {name: totals[f"_phase_{name}"] for name in PHASE_FILTERS}
        by_status = {st: totals[st] for st in OrderStatus.values}
        live_orders_count = totals["_live"]
        escrow_held = totals["_escrow"] or 0

        orders_data = {
            "live": live_orders_count,
            "byStatus": by_status,
            "escrowHeld": escrow_held,
        }

        # 3. Verifications
        pending_vr = VerificationRequest.objects.filter(status=VerificationStatus.PENDING).select_related("user")
        v_counts = pending_vr.aggregate(n=Count("id"), late=Count("id", filter=Q(sla_due_at__lt=now)))
        pending_v_count, over_sla_v = v_counts["n"], v_counts["late"]
        top_v = [
            {
                "id": str(v.id),
                "userId": str(v.user_id),
                "email": v.user.email or v.user.phone if v.user else "",
                "kind": v.kind,
                "slaDueAt": v.sla_due_at.isoformat() if v.sla_due_at else None,
                "isOverSla": (v.sla_due_at < now) if v.sla_due_at else False,
            }
            for v in pending_vr.order_by("sla_due_at")[:5]
        ]
        verifications_data = {
            "pending": pending_v_count,
            "overSla": over_sla_v,
            "top": top_v,
        }

        # 4. Campaigns
        pending_c = Campaign.objects.filter(moderation_status=ModerationStatus.PENDING_REVIEW)
        pending_c_count = counts["campaigns_pending"]
        oldest_c = pending_c.order_by("submitted_at").first()
        campaigns_data = {
            "pending": pending_c_count,
            "oldestSubmittedAt": oldest_c.submitted_at if oldest_c else None,
        }

        # 5. Reports
        open_reports = AbuseReport.objects.filter(
            status__in=[AbuseReportStatus.PENDING, AbuseReportStatus.INVESTIGATING]
        )
        reports_data = {
            "open": counts["reports_open"],
            "totalFlags": counts["reports_total"],
            "top": [
                {
                    "id": str(r.id),
                    "targetType": r.target_type,
                    "targetId": str(r.target_id),
                    "reason": r.reason,
                    "createdAt": r.created_at.isoformat() if r.created_at else None,
                }
                for r in open_reports.order_by("-created_at")[:5]
            ],
        }

        # 6. Disputes
        open_disputes = Dispute.objects.filter(status=DisputeStatus.OPEN).select_related("order")
        next_d = open_disputes.order_by("sla_due_at").first()
        disputes_data = {
            "open": counts["disputes_open"],
            "next": {
                "id": str(next_d.id),
                "orderId": str(next_d.order_id),
                "orderTitle": next_d.order.title if next_d.order else "",
                "slaDueAt": next_d.sla_due_at.isoformat() if next_d.sla_due_at else None,
            }
            if next_d
            else None,
        }

        # 7. Alerts
        active_alerts = BidAlert.objects.filter(status__in=[BidAlertStatus.PENDING, BidAlertStatus.FROZEN])
        alerts_data = {
            "active": counts["alerts_active"],
            "recent": [
                {
                    "id": str(a.id),
                    "type": a.alert_type,
                    "severity": a.severity,
                    "description": (
                        a.details.get("reason", a.alert_type) if isinstance(a.details, dict) else str(a.details)
                    ),
                    "createdAt": a.created_at.isoformat() if a.created_at else None,
                }
                for a in active_alerts.order_by("-created_at")[:5]
            ],
        }

        # 8. Recent Audit & Hash Chain
        recent_logs = AuditLog.objects.select_related("actor").order_by("-created_at")[:5]
        recent_audit_data = [
            {
                "id": str(log.id),
                "action": log.action,
                "actorEmail": log.actor.email or log.actor.phone if log.actor else "system",
                "target": log.target,
                "timestamp": log.created_at,
            }
            for log in recent_logs
        ]

        chain_data = _cached_chain_status()

        return Response(
            {
                **_headline(escrow_held, phases, counts),
                "accounts": accounts_data,
                "orders": orders_data,
                "verifications": verifications_data,
                "campaigns": campaigns_data,
                "reports": reports_data,
                "disputes": disputes_data,
                "alerts": alerts_data,
                "recentAudit": recent_audit_data,
                "auditChain": chain_data,
            }
        )


@extend_schema(tags=["Admin - System"])
class AdminCountsView(APIView):
    """Badge counters for the admin navigation header."""

    permission_classes = [RequireAdminRoles(AdminRole.SUPER_ADMIN, AdminRole.TRUST_SAFETY, AdminRole.FINANCE)]

    @extend_schema(responses={200: AdminCountsOutput})
    def get(self, request: Request) -> Response:
        counts = count_many(
            verifications=VerificationRequest.objects.filter(status=VerificationStatus.PENDING),
            campaigns=Campaign.objects.filter(moderation_status=ModerationStatus.PENDING_REVIEW),
            disputes=Dispute.objects.filter(status=DisputeStatus.OPEN),
            reports=AbuseReport.objects.filter(status__in=[AbuseReportStatus.PENDING, AbuseReportStatus.INVESTIGATING]),
            alerts=BidAlert.objects.filter(status__in=[BidAlertStatus.PENDING, BidAlertStatus.FROZEN]),
            notifications=Notification.objects.filter(user=request.user, read_at__isnull=True),
            support=SupportTicket.objects.filter(status=TicketStatus.OPEN),
        )
        return Response(counts)  # one round trip for every badge
